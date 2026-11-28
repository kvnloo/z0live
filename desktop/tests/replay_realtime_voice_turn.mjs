// Replay provider events into the production client turn handler and real loopback broker.
import assert from 'node:assert/strict';
import {realtimeVoiceTurn} from '../realtime-voice-turn.mjs';
const [base, sid] = process.argv.slice(2);
const post = async (path, body) => {
  const res = await fetch(base + path, {method:'POST', headers:{
    'Content-Type':'application/json', Authorization:'Bearer ' + process.env.REPLAY_TOKEN},
    body:JSON.stringify(body)});
  assert.equal(res.status, 200, await res.clone().text());
  return res.json();
};
let submissions = 0;
const voice = realtimeVoiceTurn({waitMs: 350,
  record:(id, text)=>post('/v1/events', [{session_id:sid,type:'user_transcript',text,
    data:{event_id:'realtime-final:'+id,final:true}}]),
  submit: body => { submissions++; return post('/v1/tools/set_voice_preference', body); },
});
const reply = n => voice.apply({response_id:'r'+n}, {session_id:sid, call_id:'c'+n, arguments:{request:'use Cedar'}});
const event = (type, data={}) => voice.observe({type,...data});
const final = (n, transcript) => event('conversation.item.input_audio_transcription.completed', {item_id:'u'+n, transcript});
const start = n => {
  event('input_audio_buffer.speech_started');
  event('input_audio_buffer.committed', {item_id:'u'+n});
  event('response.created', {response:{id:'r'+n}});
};
start(1);
const late = reply(1); // function arrives first
assert.equal(submissions, 0);
final(1, 'Could you switch to a deeper  voice, please?');
assert.match((await late).say, /Next OpenAI Realtime call uses Cedar/);
start(2);
final(2, 'Talk faster, please!'); // transcript arrives first
assert.equal((await reply(2)).ok, true);
start(3);
const missing = reply(3);
final(99, 'Use Marin.'); // different item must not release it
assert.equal((await missing).ok, false);
start(4);
const stale = reply(4);
start(5); // interrupt before the old transcript arrives
final(4, 'Use Marin.');
assert.equal((await stale).ok, false);
assert.equal((await reply(4)).ok, false);
final(5, 'Can you use the clip I sent to make a video about Cedar trees?');
assert.equal((await reply(5)).ok, false); // broker ignores the paraphrase even for non-voice intent
assert.equal(submissions, 3);
