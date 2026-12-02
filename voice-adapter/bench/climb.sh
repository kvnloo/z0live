#!/bin/sh
# climb.sh REV ARM... -- Liquid hill climb rounds (t_a03d3f07). Each arm = 10 calls x 5 turns, the replay-A utterances and order.
# Frozen rubric: primary first_audio p50/p95 (e2e_stages.py); gates in the ledger; one ledger row per round with the host load.
W=/Volumes/storage/agents/poteto/z0live-e2e
H=/Users/kvn/workspace/wt/z0live-liquid-climb/voice-adapter
U=/Users/kvn/.local/share/z0live/latency/e2e-t_f8f0b79a/utts
WH=/Volumes/storage/agents/hf/whisper-large-v3-turbo-local
LEDGER=$W/climb-ledger.tsv
REV=$1; shift
load() { sysctl -n vm.loadavg | tr -d '{}' | awk '{print $1}'; }
run() {
  label=$1; stack=$2; shift 2
  n=0  # wait (max 10 min) for the host to settle: contention broke 2 of 3 earlier runs
  while [ "$(load | cut -d. -f1)" -ge "${MAX_LOAD:-10}" ] && [ $n -lt 60 ]; do sleep 10; n=$((n+1)); done
  l0=$(load)
  rm -rf "$W/runs/$label"
  LOCAL_SERVER_READY_S=300 taskpolicy -t 0 -l 0 env -u PYTHONPATH "$W/venv/bin/python" "$H/bench/local_e2e.py" "$W/runs/$label" 10 5 "$U" \
    --label "$label" --rev "$REV" --threads 2 --trim-lead --whisper-model "$WH" --gemma "$W/models/gemma4-e4b.gguf" --stack "$stack" "$@" \
    > "$W/runs/$label.out" 2>&1
  l1=$(load)
  python3 -I "$H/bench/e2e_stages.py" --json "$W/runs/$label.json" "$W/runs/$label" > "$W/runs/$label.log"
  python3 -I "$H/bench/e2e_answers.py" "$W/runs/$label" > "$W/runs/$label.answers.tsv"
  ncpu=$(sysctl -n hw.ncpu)
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$label" "$REV" "$stack $*" "$l0" "$l1" "$ncpu" "$W/runs/$label.json" >> "$LEDGER"
  echo "$label done $(date +%T) load $l0 -> $l1"
}
for arm in "$@"; do
  case $arm in
    A)  run A-shipped   stt=liquid25,tts=liquid25,brain=gemma ;;
    C)  run C-whisper-lure-gemma stt=whisper,tts=lure,brain=gemma ;;
    a1) run a1-l3stt-l25tts stt=liquid3,tts=liquid25,brain=gemma ;;
    a2) run a2-l3stt-lure stt=liquid3,tts=lure,brain=gemma ;;
    c1) run c1-l25stt-l3tts stt=liquid25,tts=liquid3,brain=gemma ;;
    c2) run c2-whisper-l3tts stt=whisper,tts=liquid3,brain=gemma ;;
    b)  run b-whisper-lure-lfm3 stt=whisper,tts=lure,brain=lfm3 ;;
    ab) run ab-l3both stt=liquid3,tts=liquid3,brain=gemma --share-l3 ;;
    abc) run abc-l3both-lfm3 stt=liquid3,tts=liquid3,brain=lfm3 --share-l3 ;;
    A2|A3) run A-shipped-$arm stt=liquid25,tts=liquid25,brain=gemma ;;
    ab2) run ab-l3both-2 stt=liquid3,tts=liquid3,brain=gemma --share-l3 ;;
    abc2|abc3) run abc-l3both-lfm3-$arm stt=liquid3,tts=liquid3,brain=lfm3 --share-l3 ;;
    b3) run b3-l25-l25-lfm3 stt=liquid25,tts=liquid25,brain=lfm3 ;;
    e1) run e1-abc-audioQ4_0 stt=liquid3,tts=liquid3,brain=lfm3 --share-l3 --lfm3-quant Q4_0 ;;
    e2) run e2-abc-audioQ8_0 stt=liquid3,tts=liquid3,brain=lfm3 --share-l3 --lfm3-quant Q8_0 ;;
    e3) run e3-abc-brainQ4KM stt=liquid3,tts=liquid3,brain=lfm3 --share-l3 --brain-quant Q4_K_M ;;
    e4) run e4-abc-threads4 stt=liquid3,tts=liquid3,brain=lfm3 --share-l3 --threads 4 ;;
    f1|f1b) run f1-ab-audioQ8_0-$arm stt=liquid3,tts=liquid3,brain=gemma --share-l3 --lfm3-quant Q8_0 ;;
    f2) run f2-ab-audioQ8_0-threads4 stt=liquid3,tts=liquid3,brain=gemma --share-l3 --lfm3-quant Q8_0 --threads 4 ;;
    f3) run f3-ab-audioQ4KM-threads4 stt=liquid3,tts=liquid3,brain=gemma --share-l3 --threads 4 ;;
    A4) run A-shipped-A4 stt=liquid25,tts=liquid25,brain=gemma ;;
    *)  echo "unknown arm $arm" ;;
  esac
done
