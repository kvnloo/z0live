"""Decode the first actual WebRTC share frame, against a real scratch TV service.

Usage: python passthru/e2e_share_first_frame.py TV_CHECKOUT OCR_EXECUTABLE OUTPUT_DIR
OCR_EXECUTABLE takes a PNG path and prints recognized text (see TV shots/share_paint_ocr.swift).
"""
import asyncio
import json
import re
from pathlib import Path
import struct
import subprocess
import sys
from urllib.parse import urlsplit
import zlib

from aiohttp import web
from aiortc import RTCPeerConnection, RTCSessionDescription, RTCConfiguration

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import passthru

ROOM = '''<!doctype html><button>Share screen</button><script>
document.querySelector('button').onclick = async () => {
  const pc = new RTCPeerConnection({iceServers: []});
  window.pc = pc;
  const stream = await navigator.mediaDevices.getDisplayMedia({video: true});
  stream.getTracks().forEach(track => pc.addTrack(track, stream));
  await pc.setLocalDescription(await pc.createOffer());
  if (pc.iceGatheringState !== 'complete') await new Promise(resolve => {
    pc.onicegatheringstatechange = () => { if (pc.iceGatheringState === 'complete') resolve(); };
  });
  const reply = await fetch('/signal', {method: 'POST', body: JSON.stringify(pc.localDescription)});
  await pc.setRemoteDescription(await reply.json());
};
</script>'''


class Call:
    closed = False
    spawn = staticmethod(asyncio.create_task)

    def __init__(self, ident, path):
        self.id = ident
        self.trace = lambda ev, **data: self.events.append((ev, data))
        self.trace.path = path
        self.events = []


def store_png(frame, out):
    def chunk(tag, data):
        return struct.pack('!I', len(data)) + tag + data + struct.pack('!I', zlib.crc32(tag + data))
    pixels = frame.to_ndarray(format='rgb24')
    header = struct.pack('!IIBBBBB', frame.width, frame.height, 8, 2, 0, 0, 0)
    scanlines = b''.join(b'\0' + row.tobytes() for row in pixels)
    out.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(scanlines)) + chunk(b'IEND', b''))


async def receive(case, tv, call_path, output, marker):
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    track_arrived = asyncio.get_running_loop().create_future()
    pc.on('track', track_arrived.set_result)

    async def signal(req):
        await pc.setRemoteDescription(RTCSessionDescription(**await req.json()))
        await pc.setLocalDescription(await pc.createAnswer())
        return web.json_response(dict(sdp=pc.localDescription.sdp, type=pc.localDescription.type))

    async def room(req):
        return web.Response(text=ROOM, content_type='text/html')

    async def positive(req):
        return web.Response(text=f'<body style="font: bold 96px sans-serif;color:black;background:white">{marker}</body>',
                            content_type='text/html')

    app = web.Application()
    app.router.add_get('/room', room)
    app.router.add_get('/private-control', positive)
    app.router.add_post('/signal', signal)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    base = 'http://127.0.0.1:' + str(runner.addresses[0][1])
    call = Call('e2e-' + case, call_path)
    leg = call.passthru = passthru.Passthru(call, tv=tv)
    try:
        assert await leg.start(base + '/room', share=base + '/private-control' if case == 'control' else '')
        if case == 'guest':
            message = await passthru.execute(call, 'share', 'canvas')
            assert message == 'Sharing the canvas with the meeting.', message
        try:
            async with asyncio.timeout(18):
                track = await track_arrived
                frame = await track.recv()
        except TimeoutError:
            raise RuntimeError(str(call.events)) from None
        store_png(frame, output)
        return dict(width=frame.width, height=frame.height, first_decoded_pts=frame.pts)
    finally:
        await leg.stop('fixture_end', close=case == 'guest')
        await pc.close()
        await runner.cleanup()


def main():
    tv_checkout, ocr, output = [Path(x).resolve() for x in sys.argv[1:]]
    sys.path.insert(0, str(tv_checkout))
    from test_radar_share import ShareTest, CALL, MARKERS, TOKEN
    output.mkdir(parents=True, exist_ok=True)
    fixture = ShareTest()
    try:
        fixture.setUp()
        owner = fixture.http('/api/radar')[1]
        assert MARKERS[0].encode() in owner
        tv = passthru.ShareTV(urlsplit(fixture.base).port, fixture.tmp / '.config/z0live/tv-token')
        call_path = Path(CALL + '-test.jsonl')
        receipt = {}
        for case in ('control', 'guest'):
            png = output / f'{case}-first-frame.png'
            receipt[case] = asyncio.run(receive(case, tv, call_path, png, MARKERS[0]))
            text = subprocess.check_output([str(ocr), str(png)], text=True)
            normalize = lambda s: re.sub('[^a-z0-9]', '', s.lower())
            receipt[case]['private_marker_hits'] = sum(normalize(m) in normalize(text) for m in (*MARKERS, TOKEN))
            receipt[case]['ocr'] = text.splitlines()
        print(json.dumps(receipt), flush=True)
        assert receipt['control']['private_marker_hits'] > 0, 'positive control did not detect the marker'
        assert receipt['guest']['private_marker_hits'] == 0, 'first guest frame contained a private marker'
        guest_text = normalize(' '.join(receipt['guest']['ocr']))
        assert 'referenceradar' in guest_text and 'privatesession' in guest_text, 'guest canvas did not render'
        assert fixture.state()['sources'] == [], 'producer did not release on close'
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    main()
