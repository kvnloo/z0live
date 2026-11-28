// Execute the actual page callback with a simulated data channel and media element.
// No microphone, network, credentials or physical audio device are required.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {createHash, webcrypto} from 'node:crypto';

const load = file => fs.readFileSync(new URL('../' + file, import.meta.url), 'utf8');
const client = load('gesture-client.mjs');
const pageCallback = client.match(/await page\.evaluate\((\(\{base,token\}\)=>\{[\s\S]*?\n\}),\{base,token\}\);/)[1];
const fixture = process.env.Z0LIVE_PREVIEW_FIXTURE && JSON.parse(fs.readFileSync(process.env.Z0LIVE_PREVIEW_FIXTURE, 'utf8'));
const wav = fixture ? Buffer.from(fixture.clip.audio_b64, 'base64') :
  process.env.Z0LIVE_REALTIME_PREVIEW_WAV ? fs.readFileSync(process.env.Z0LIVE_REALTIME_PREVIEW_WAV) : Buffer.from('AA==', 'base64');
const previewResult = fixture?.tool_result ?? {ok:true, kind:'preview', voice:'cedar', say:"Here's Cedar.", preview:{voice:'cedar', endpoint:'/v1/voice/preview'}};
const hash = b => createHash('sha256').update(b).digest('hex');
const data = (value={ok:true}) => ({ok:true,json:async()=>value,text:async()=>''});

async function requestPreview(mode, {deferResponseDone=false,deferTranscript=false,deferTool=false, brokerResult=previewResult}={}) {
  const state = {}, sent = [], posts = [], played = [], revoked = [];
  let closed = 0, releaseRender;
  const render = new Promise(r=>releaseRender=r);
  const dc = {readyState:'open', send(raw){sent.push(JSON.parse(raw));}};
  const ctx = vm.createContext({window:{}, document:{querySelector:s=>s==='#state'?state:{}},
    navigator:{mediaDevices:{getUserMedia:async()=>({getTracks:()=>[]})}},
    RTCPeerConnection:class {createDataChannel(){queueMicrotask(()=>dc.onopen());return dc;} createOffer(){return {sdp:''};} async setLocalDescription(){} async setRemoteDescription(){} close(){closed++;}},
    Audio:class {constructor(blob){this.blob=blob;} async play(){played.push(this);if(mode==='play_rejected')throw Error('autoplay denied');} pause(){this.paused=true;}},
    URL:{createObjectURL:blob=>blob,revokeObjectURL:blob=>revoked.push(blob)}, Blob, atob, crypto:webcrypto, AbortSignal, AbortController,
    setInterval:()=>0, clearInterval(){}, clearTimeout, setTimeout:(fn,ms)=>ms===250?setTimeout(fn,1):0,
    fetch:async(url, options={})=>{
      if(url.startsWith('https://api.openai.com/'))return data();
      const p = new URL(url).pathname;
      posts.push([p,options.body && JSON.parse(options.body)]);
      if(p==='/v1/inbox')return data({after:0,has_more:false,messages:[]});
      if(p==='/v1/realtime/session')return data({session_id:'isolated',value:'fixture'});
      if(p==='/v1/events'||p==='/v1/sessions/isolated/end')return data();
      if(p==='/v1/tools/set_voice_preference')return data(brokerResult);
      if(p==='/v1/tools/configure_lanes')return data({ok:true,say:'Lanes unchanged.'});
      if(p==='/v1/voice/preview') {
        if(mode==='render_failed')return data({ok:false,say:"I couldn't render that sample."});
        if(mode==='fetch_failed')throw Error('network down');
        if(mode==='slow_render') {
          await Promise.race([render,new Promise((_,reject)=>options.signal?.addEventListener('abort',()=>reject(options.signal.reason),{once:true}))]);
        }
        return data({ok:true,audio_b64:wav.toString('base64')});
      }
      throw Error('unexpected path '+p);
    }});
  vm.runInContext(load('voice-preview-player.js'),ctx);
  vm.runInContext(load('realtime-voice-turn.mjs').replace('export function realtimeVoiceTurn','globalThis.z0liveRealtimeVoiceTurn = function'),ctx);
  vm.runInContext(`(${pageCallback})({base:'https://fixture.invalid',token:'fixture'})`,ctx);
  await ctx.window.z0live.toggle();
  const emit = e => dc.onmessage({data:JSON.stringify(e)});
  await emit({type:'input_audio_buffer.committed',item_id:'input1'});
  const finalize = ()=>emit({type:'conversation.item.input_audio_transcription.completed',item_id:'input1',transcript:'Let me hear Cedar.'});
  if(!deferTranscript)await finalize();
  await emit({type:'response.created',response:{id:'r1'}});
  const invoke = ()=>emit({type:'response.function_call_arguments.done',response_id:'r1',call_id:'x',name:'set_voice_preference',arguments:JSON.stringify({request:'Let me hear Cedar.'})});
  const tool = deferTool?undefined:invoke();
  if(!deferResponseDone)await emit({type:'response.done',response:{id:'r1',status:'completed'}});
  const outputs = ()=>sent.filter(e=>e.type==='conversation.item.create').map(e=>JSON.parse(e.item.output));
  const continuations = ()=>sent.filter(e=>e.type==='response.create');
  const hasFetch = ()=>posts.some(([p])=>p==='/v1/voice/preview');
  const until = async check=>{
    for(let i=0;i<200;i++) { if(check())return; await new Promise(r=>setTimeout(r,1)); }
    assert.fail('expected preview activity did not occur');
  };
  return {state, played, revoked, posts, emit, tool, invoke, finalize, outputs, continuations, hasFetch, closed:()=>closed, end:ctx.window.z0live.end, releaseRender, until};
}

for(const lateArguments of [false,true]) {
  test(`barge-in silences a voice tool with late ${lateArguments?'arguments':'transcript'}`,async()=>{
    const r=await requestPreview('success',{deferResponseDone:true,deferTranscript:true,deferTool:lateArguments});
    if(!lateArguments) {
      await r.until(()=>r.posts.some(([p,b])=>p==='/v1/events'&&b?.[0]?.type==='tool_call'));
      await new Promise(resolve=>setImmediate(resolve)); // let the tool enter its transcript wait
    }
    await r.emit({type:'input_audio_buffer.speech_started',item_id:'input2'});
    const stop=()=>r.emit({type:'input_audio_buffer.speech_stopped',item_id:'input2'});
    if(lateArguments)await stop(); // a quiet floor does not make an old response current again
    const tool=lateArguments?r.invoke():r.tool;
    await r.finalize();
    await r.emit({type:'response.done',response:{id:'r1',status:'cancelled'}});
    await tool;
    assert.equal(r.continuations().length,0,'interrupted voice tool must not start a reply');
    assert.equal(r.played.length,0);
    assert(!r.hasFetch());
    assert(!r.posts.some(([p])=>p==='/v1/tools/set_voice_preference'));
    assert.deepEqual(r.outputs(),[{ok:false,cancelled:true}]);
    if(!lateArguments)await stop();
    await r.emit({type:'input_audio_buffer.committed',item_id:'input2'});
    await r.emit({type:'response.created',response:{id:'r2'}});
    await r.emit({type:'response.function_call_arguments.done',response_id:'r2',call_id:'y',name:'configure_lanes',arguments:'{}'});
    await r.emit({type:'response.done',response:{id:'r2',status:'completed'}});
    assert.equal(r.continuations().length,1);
    assert.equal(r.outputs()[1].say,'Lanes unchanged.');
  });
}

test('missing transcript without interruption reports no setting change',async()=>{
  const r=await requestPreview('success',{deferTranscript:true});
  await r.emit({type:'conversation.item.input_audio_transcription.failed',item_id:'input1'});
  await r.tool;
  assert(!r.posts.some(([p])=>p==='/v1/tools/set_voice_preference'));
  assert.match(r.outputs()[0].say,/No voice setting changed/);
  assert.equal(r.continuations().length,1);
});

test('barge-in also silences a queued non-preview voice receipt',async()=>{
  const r=await requestPreview('success',{deferResponseDone:true,brokerResult:{ok:true,say:'Next call uses Cedar.'}});
  await r.tool;
  assert(r.posts.some(([p])=>p==='/v1/tools/set_voice_preference'));
  await r.emit({type:'input_audio_buffer.speech_started',item_id:'input2'});
  await r.emit({type:'input_audio_buffer.speech_stopped',item_id:'input2'});
  await r.emit({type:'response.done',response:{id:'r1',status:'cancelled'}});
  assert.equal(r.continuations().length,0,'interrupted voice tool must not start a reply');
  assert.deepEqual(r.outputs(),[{ok:false,cancelled:true}]);
});

test('renderer rejection reaches Realtime as a failure, without closing the call', async()=>{
  const r = await requestPreview('render_failed');
  await r.tool;
  assert(r.hasFetch());
  assert.equal(r.played.length,0);
  assert.equal(r.outputs().length,1);
  assert.equal(r.outputs()[0].ok,false);
  assert.match(r.outputs()[0].say,/couldn.t play.*Cedar/i);
  assert.equal(r.continuations().length,1);
  assert.equal(r.closed(),0);
});

test('fast rejection waits for a completed response before dispatching its receipt',async()=>{
  const r = await requestPreview('render_failed',{deferResponseDone:true});
  await r.tool;
  assert(r.hasFetch());
  assert.equal(r.continuations().length,0);
  assert.equal(r.outputs().length,0);
  await r.emit({type:'response.done',response:{id:'r1',status:'completed'}});
  assert.match(r.outputs()[0].say,/couldn.t play.*Cedar/i);
  assert.equal(r.continuations().length,1);
});

for (const resumeBeforeDone of [false,true]) {
  test(`barge-in discards a queued rejection even if speech ${resumeBeforeDone?'has stopped':'continues'} at response.done`,async()=>{
    const r = await requestPreview('render_failed',{deferResponseDone:true});
    await r.tool; // The render rejected before the original response ended.
    assert(r.hasFetch());
    assert.equal(r.continuations().length,0);
    await r.emit({type:'input_audio_buffer.speech_started',item_id:'input2'});
    const stop = ()=>r.emit({type:'input_audio_buffer.speech_stopped',item_id:'input2'});
    if(resumeBeforeDone)await stop();
    await r.emit({type:'response.done',response:{id:'r1',status:'cancelled'}});
    assert.equal(r.continuations().length,0,'stale preview must not start a response');
    assert.deepEqual(r.outputs(),[{ok:false,kind:'preview',voice:'cedar',playback:'cancelled'}]);
    assert.equal(r.played.length,0);
    if(!resumeBeforeDone)await stop();
    await r.emit({type:'input_audio_buffer.committed',item_id:'input2'});
    await r.emit({type:'response.created',response:{id:'r2'}});
    await r.emit({type:'response.function_call_arguments.done',response_id:'r2',call_id:'y',name:'configure_lanes',arguments:'{}'});
    await r.emit({type:'response.done',response:{id:'r2',status:'completed'}});
    assert.equal(r.continuations().length,1,'next ordinary tool still starts its response');
    assert.equal(r.outputs()[1].say,'Lanes unchanged.');
  });
}

test('Cedar preview completes before the Realtime receipt', async()=>{
  const r = await requestPreview('success');
  await r.until(()=>r.played.length===1);
  const audio = r.played[0];
  assert.equal(hash(Buffer.from(await audio.blob.arrayBuffer())),hash(wav));
  assert.equal(r.outputs().length,0);
  assert.equal(r.continuations().length,0);
  audio.onended();
  await r.tool;
  assert.equal(r.outputs()[0].ok,true);
  assert.match(r.outputs()[0].say,/played.*Cedar/i);
  assert.equal(r.continuations().length,1);
  assert.equal(r.revoked.length,1);
  assert.equal(r.closed(),0);
});

for (const mode of ['fetch_failed','play_rejected','media_error']) {
  test(`${mode} reports that Cedar did not play`,async()=>{
    const r = await requestPreview(mode);
    if(mode==='media_error') { await r.until(()=>r.played.length===1); r.played[0].onerror?.(); }
    await r.tool;
    assert(r.hasFetch());
    assert.equal(r.outputs().length,1);
    assert.equal(r.outputs()[0].ok,false);
    assert.match(r.outputs()[0].say,/couldn.t play.*Cedar/i);
    assert.equal(r.continuations().length,1);
    assert.equal(r.closed(),0);
    if(mode!=='fetch_failed')assert.equal(r.revoked.length,1);
  });
}

test('barge-in halts active playback without a spoken receipt',async()=>{
  const r = await requestPreview('success');
  await r.until(()=>r.played.length===1);
  await r.emit({type:'input_audio_buffer.speech_started'});
  await r.tool;
  assert.equal(r.played[0].paused,true);
  assert.equal(r.revoked.length,1);
  assert.equal(r.outputs().length,1); // close the outstanding tool call silently
  assert.equal(r.outputs()[0].say,undefined);
  assert.equal(r.continuations().length,0);
  assert.equal(r.closed(),0);
});

test('ending stops a pending render without a late receipt or playback',async()=>{
  const r = await requestPreview('slow_render');
  await r.until(r.hasFetch);
  await r.end();
  r.releaseRender();
  await r.tool;
  assert.equal(r.played.length,0);
  assert.equal(r.outputs().length,0);
  assert.equal(r.continuations().length,0);
  assert.equal(r.closed(),1);
  assert.match(r.state.textContent,/Ready/);
});
