"""Disposable real tailnet/Chromium test, synthetic audio only. Run as a module."""
import argparse
import asyncio
import base64
from contextlib import AsyncExitStack
import hashlib
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession
from .guest_profile import GUEST_PROFILE_NAME
from .notes.store import NotesStore
from .selftest import ASR, Speaker, tts
from .server import Meetings, stop_process, tailnet_ip
from .web import create_app, issue_invite, start_web


async def until(fn, timeout=35):
    async with asyncio.timeout(timeout):
        while not (value := await asyncio.to_thread(fn)):
            await asyncio.sleep(.2)
        return value


def port(ip, kind):
    with socket.socket(type=kind) as sock:
        sock.bind((ip, 0))
        return sock.getsockname()[1]


class CDP:
    def __init__(self, ws):
        self.ws, self.seq = ws, 0

    async def call(self, method, **params):
        self.seq += 1
        await self.ws.send_json({'id': self.seq, 'method': method, 'params': params})
        async with asyncio.timeout(20):
            while (reply := await self.ws.receive_json()).get('id') != self.seq:
                pass
        if 'error' in reply:
            raise RuntimeError(reply['error'])
        return reply['result']

    async def eval(self, expression):
        result = await self.call('Runtime.evaluate', expression=expression, awaitPromise=True,
                                 returnByValue=True, userGesture=True)
        if 'exceptionDetails' in result:
            raise RuntimeError(result['exceptionDetails']['text'])
        return result['result'].get('value')

    async def until(self, expression, timeout=30):
        async with asyncio.timeout(timeout):
            while not (value := await self.eval(expression)):
                await asyncio.sleep(.2)
            return value


async def run(a):
    root = Path(a.run).absolute()
    root.mkdir(mode=0o700)
    ip = tailnet_ip()
    web_port = port(ip, socket.SOCK_STREAM)
    origin = f'https://{a.hostname}:{web_port}'
    cert, key = root / 'cert.pem', root / 'key.pem'
    # Test-only self-signed cert; Chrome trusts this specific ephemeral key for the run.
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', f'/CN={a.hostname}', '-keyout', str(key), '-out', str(cert)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pub = subprocess.check_output(['openssl', 'x509', '-in', cert, '-pubkey', '-noout'])
    der = subprocess.check_output(['openssl', 'pkey', '-pubin', '-outform', 'DER'], input=pub)
    pin = base64.b64encode(hashlib.sha256(der).digest()).decode()
    ask = root / 'guest.wav'
    tts('Hermes, what is the capital of Japan? Please answer me.', 'Samantha', ask)
    pair = tts('Switch to paired brainstorming mode.', 'Alex', root / 'pair.wav')
    back = tts('Turn off paired mode.', 'Alex', root / 'back.wav')
    m = Meetings(root / 'room', bot_python=sys.executable)
    store = NotesStore(root / 'notes')
    mid = store.create()
    async with AsyncExitStack() as stack:
        asr = ASR(root)
        stack.callback(asr.close)
        await asyncio.to_thread(asr.wait)
        start = m.start('tailnet', 'synthetic-proof', port(ip, socket.SOCK_STREAM), port(ip, socket.SOCK_DGRAM),
                        bot_args=['--voice-url', '', '--asr-url', asr.url, '--notes-dir', str(store.root),
                                  '--meeting-id', mid, '--guest-config', a.guest_config])
        stack.callback(m.leave)
        state = m.state()
        app = create_app(state=state, keys=m.keys(), origin=origin, notes=lambda _: store.record(mid), notes_store=store)
        runner = await start_web(app, cert_file=cert, key_file=key)
        stack.push_async_callback(runner.cleanup)
        for pid in (state['server_pid'], __import__('os').getpid()):
            print('lsof evidence', pid, m.listeners(pid), flush=True)
        listeners = m.listeners(__import__('os').getpid())
        assert [x for x in listeners if '(LISTEN)' in x] == [f'TCP {ip}:{web_port} (LISTEN)'], listeners
        owner_token = m.invite(role='owner')['token']
        invite = issue_invite(m, origin, 'browser-fixture', 'full')
        guest_token = parse_qs(urlsplit(invite['link']).fragment)['token'][0]
        owner = Speaker('kevin')
        stack.push_async_callback(owner.room.disconnect)
        await owner.join(start['url'], owner_token)
        with (root / 'chrome.log').open('wb') as log:
            chrome = subprocess.Popen([a.chrome, '--headless=new', '--no-first-run', '--no-sandbox', '--disable-gpu',
                                       '--disable-background-networking', '--no-proxy-server', '--remote-debugging-port=0',
                                       f'--host-resolver-rules=MAP {a.hostname} {ip}',
                                       '--autoplay-policy=no-user-gesture-required',
                                       '--ignore-certificate-errors-spki-list=' + pin,
                                       '--user-data-dir=' + str(root / 'chrome'), 'about:blank'], stdout=log, stderr=log)
        stack.callback(stop_process, chrome)
        path = root / 'chrome/DevToolsActivePort'
        await until(path.is_file)
        cdp_port = path.read_text().splitlines()[0]
        async with ClientSession() as http:
            control = f'http://127.0.0.1:{cdp_port}'
            async with http.get(control + '/json/list') as targets:
                target = next(x for x in await targets.json() if x['type'] == 'page')
            async with http.ws_connect(target['webSocketDebuggerUrl']) as ws:
                page = CDP(ws)
                await page.call('Page.enable')
                audio = json.dumps(base64.b64encode(ask.read_bytes()).decode())
                await page.call('Page.addScriptToEvaluateOnNewDocument', source='''
                  navigator.mediaDevices.getUserMedia = async () => {
                    const ctx = new AudioContext(); await ctx.resume();
                    const dest = ctx.createMediaStreamDestination();
                    window.fixtureSpeak = async () => {
                      const bytes = Uint8Array.from(atob(AUDIO), c => c.charCodeAt(0));
                      const src = ctx.createBufferSource(); src.buffer = await ctx.decodeAudioData(bytes.buffer);
                      src.connect(dest); src.start(); await new Promise(resolve => src.onended = resolve);
                    };
                    return dest.stream;
                  };'''.replace('AUDIO', audio))
                await page.call('Page.navigate', url=invite['link'])
                await page.until("document.querySelector('#join')?.disabled === false")
                assert await page.eval('isSecureContext && location.hash === ""')
                await page.eval("document.querySelector('#join').click()")
                print('browser status:', await page.until("document.querySelector('#status').textContent.startsWith('In ') && document.querySelector('#status').textContent"), flush=True)
                await page.eval("document.querySelector('#mic').click()")
                await page.until("document.querySelector('#mic').getAttribute('aria-pressed') === 'true'")

                def status():
                    return m.status().get('bot', {})

                def count_guest():
                    return sum(s['speaker'] == invite['identity'] and 'japan' in s['text'].lower()
                               for s in store.record(mid)['transcript'])

                await page.eval('fixtureSpeak()')
                await until(lambda: count_guest() == 1)
                await asyncio.sleep(1.2)
                assert status()['mode'] == 'owner' and not status()['counts'].get('guest_requests'), status()
                print('owner-only: guest heard, no guest request', flush=True)
                await owner.say('pair', pair)
                await until(lambda: status().get('mode') == 'paired')
                await page.eval('fixtureSpeak()')
                await until(lambda: count_guest() == 2)
                await page.until("Array.from(document.querySelectorAll('#chat li')).some(x => x.textContent.startsWith('z0: Guest Hermes:') && /tokyo/i.test(x.textContent))", 45)
                assert not status()['forwarded_to_voice'], status()
                await owner.say('owner-only', back)
                await until(lambda: status().get('mode') == 'owner')
                await page.eval('fixtureSpeak()')
                await until(lambda: count_guest() == 3)
                await asyncio.sleep(1.2)
                assert status()['counts']['guest_requests'] == status()['counts']['guest_replies'] == 1, status()
                tls = ssl.create_default_context(cafile=str(cert))
                tls.check_hostname = False  # Chrome separately tests the ephemeral SPKI pin.
                path = origin + '/owner/meetings/' + mid
                for p in (path, path + '/record.json', origin + '/api/notes'):
                    async with http.get(p, ssl=tls, headers={'Authorization': 'Bearer ' + guest_token}) as resp:
                        assert resp.status == 403, resp.status
                    async with http.get(p, ssl=tls, headers={'Authorization': 'Bearer ' + owner_token}) as resp:
                        assert resp.status == 200, resp.status
                        assert 'japan' in (await resp.text()).lower()
                ready = next(json.JSONDecoder().raw_decode(line)[0]
                             for line in (m.dir / 'bot.log').read_text().splitlines() if '"event": "guest.ready"' in line)
                assert ready['profile'] == GUEST_PROFILE_NAME and ready['tools'] == []
                print('guest host:', ready, flush=True)
                speakers = {s['speaker'] for s in store.record(mid)['transcript']}
                assert speakers == {'kevin', invite['identity']}, speakers
                print('PASS: transcript speakers, notes access, owner → paired → owner, one browser reply', flush=True)
                await page.eval("document.querySelector('#leave').click()")
    assert not m.listeners(state['server_pid']) and not m.listeners(ready['pid'])
    print('test room and guest child stopped', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True)
    parser.add_argument('--chrome', required=True)
    parser.add_argument('--hostname', required=True, help='Studio MagicDNS hostname ending in .ts.net')
    parser.add_argument('--guest-config', required=True)
    asyncio.run(run(parser.parse_args()))
