#!/usr/bin/env python3
"""MLX Whisper STT helper for climb_stack.py. Run with the python of a venv that has mlx_audio.

Protocol: stdin frames of <uint32 sample count> + int16 16 kHz PCM; stdout one JSON line {"text": ...} per frame.
A ready line {"ready": true} follows the warm-up.
usage: stt_helper.py --model <repo-or-dir>
"""
import argparse
import json
import os
import struct
import sys

import numpy as np

os.environ.setdefault('HF_HUB_OFFLINE', '1')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--model', default='mlx-community/whisper-large-v3-turbo')
    args = ap.parse_args()
    from mlx_audio.stt.utils import load_model
    model = load_model(args.model)

    def transcribe(pcm):
        out = model.generate(pcm.astype(np.float32) / 32768, language='en', verbose=False)
        return (getattr(out, 'text', None) or str(out)).strip()

    transcribe(np.zeros(16000, np.int16))
    sys.stdout.write(json.dumps({'ready': True}) + '\n')
    sys.stdout.flush()
    rd = sys.stdin.buffer
    while head := rd.read(4):
        n, = struct.unpack('<I', head)
        pcm = np.frombuffer(rd.read(n * 2), '<i2')
        sys.stdout.write(json.dumps({'text': transcribe(pcm)}) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
