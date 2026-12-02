# Liquid hill climb on the local voice engine (t_a03d3f07, 2026-12-02)

Question: how far do Liquid's models push the local cascade (`local_voice_server.py`, PR #253)?
Answer: **nothing beat the shipped config.** LFM3-Audio-2B matches LFM2.5-Audio within noise; it does not beat it.
The 0.42 s config is not comparable on this harness (see Controls).

## Preregistered rubric (frozen)
- Primary: end of speech to first audio, p50 / p95 ms, 50-turn replay (`bench/local_e2e.py`, 10 calls x 5 turns,
  25 utterances x 2, smart-turn @200 ms, `--trim-lead`, `--threads 2`; measured by `bench/e2e_stages.py`).
- Gates: replay correctness >= 48/50 (`bench/climb_grade.py`, a fixed key); SLM suite z0live-slm-lane-v1 not below Gemma (28/30);
  Dessa gap/overlap/backchannel reported.
- A kept change must beat the control in the same host-load bucket (1-min load / 18 CPUs recorded per run; the driver waits for load < 10).
- Rounds: `bench/climb.sh REV ARM...`. Ledger: `/Volumes/storage/agents/poteto/z0live-e2e/climb-ledger.tsv`
  (label, rev, stack, load before, load after, ncpu, receipt JSON). Receipts: `.../z0live-e2e/runs/<label>.{json,log,answers.tsv}`.
  Rev for every row: 6f016d7 + this branch's bench files (no engine change).

## Rounds (first_audio ms, load/cpu before -> after)
| round | stack (stt,tts,brain) | p50 | p95 | correct | load/cpu |
|---|---|---|---|---|---|
| A (control, #253) | l25,l25,gemma | 678 | 1018 | 50/50 | .23->.36 |
| A2 | same | 839 | 2358 | 50/50 | .50->.28 (contended) |
| A3 | same | 520 | 741 | 50/50 | .25->.36 |
| A4 | same | 519 | 758 | 50/50 | .26->.35 |
| C (0.42 s stack on this harness) | whisper,lure,gemma | 1160 | 2520 | 48/50 | .36->.24 |
| a1 | l3,l25,gemma | 661 | 1199 | 49/49 | .24->.37 |
| a2 | l3,lure,gemma | 1160 | 2279 | 50/50 | .37->1.36 |
| c1 | l25,l3,gemma | 761 | 1442 | 50/50 | .52->.57 |
| c2 | whisper,l3,gemma | 858 | 1420 | 48/50 | .51->.22 |
| ab | l3,l3 (one server),gemma | 660 | 1330 | 50/50 | .38->1.45 |
| ab2 | same | 1018 | 1821 | 49/49 | contended |
| f1 / f1b | same, audio Q8_0 | 539 / 540 | 738 / 820 | 50/50 both | .38->.37 / .35->.28 |
| f2 | same, Q8_0, threads 4 | 540 | 720 | 50/50 | .37->.47 |
| f3 | same, Q4_K_M, threads 4 | 518 | 643 | 50/50 | .47->.26 |
| b | whisper,lure,lfm3-1.7B | 1459 | 2140 | 12/14 (14 answered; LFM3 thinking on) | |
| abc / abc2 / abc3 | l3,l3,lfm3-1.7B Q8_0 (reasoning off) | 560 / 579 / 478 | 1018 / 900 / 758 | 46/48 each | |
| b3 | l25,l25,lfm3 | 670 | 1459 | 46/48 | contended |
| e1 / e2 / e4 | abc with audio Q4_0 / Q8_0 / threads 4 | 539 / 480 / 480 | 1504 / 759 / 778 | 43/47, 44/48, 46/48 | |
| e3 | abc, brain Q4_K_M | 460 | 1202 | 42/48 | |

Clean-bucket reading (load/cpu <= 0.5, p95 < 900): A3/A4 519-520 / 741-758; f1/f1b/f2 (LFM3-Audio-2B Q8_0 for ASR+TTS, Gemma brain)
539-540 / 720-820; f3 (Q4_K_M, 4 threads) 518 / 643 on one run. Differences of 20 ms p50 are inside the A3-vs-A2 spread.
The 48/50 gate failed on every arm that used LFM3-1.7B as the brain (46/48 at best; 2 turns lost to a merged
"What rhymes with cat? Spell the word rhythm." turn, plus 'Incomplete generation: length' errors on the rhythm turn at max_tokens 96;
with Gemma as brain on the same ASR the replay was 50/50). Whisper arms heard "Hey!" for "Hey, how's it going?" (48/50).
Fewer answered turns (n=48) also means the 46/48 arms' latency percentiles skip the failed turns.

## SLM suite (slm-v1, 30 cases; receipts `z0live-e2e/slm-gemma.json`, `slm-lfm3.json`)
| model | correct | usable | first token p50 | tok/s |
|---|---|---|---|---|
| Gemma 4 E4B (control) | 28/30 | 0.933 | 36 ms | 88 |
| LFM3-1.7B Q8_0 | 27/30 | 0.833 | 19 ms | 142 |
| LFM3-1.7B Q4_K_M | 20/30 | 0.567 | 16 ms | 206 |

## Controls
- Shipped #253 stack: A, A3, A4 above. Replay-A numbers in the PR (557/940) came from a quieter host bucket; here 519-520/741-758.
- The 0.42 s / 0.53 s figure (t_7fad0726, OD-slice-4 SPEC150EC) used `od_slice_bench` (12 Lure-spoken questions, speculative STT +
  early commit), not this 50-turn replay. This branch does not port that harness, so C measures the same models without
  speculation: 1160 / 2520. The 0.42 s control was **not reproduced** here; nothing in this climb is compared against it as a number.

## Not done
- Dessa gap/overlap/backchannel: `dessa_timing.py` needs a two-track recording; this replay writes no audio. Not measured.
- No LFM3-Audio speech-to-speech arm (d): the llama.cpp server exposes ASR and TTS as separate calls on one model
  (the `ab` arm, one server for both); an LFM3-Audio-2B turn that answers directly from audio was not wired behind the Realtime WS.
- LFM3-Omni-2B, d1-Omni-2B: not run (no GGUF audio path verified).
- Whisper-turbo MLX via mlx_audio, threads 2.

## Models
Helped: none on the primary metric. LFM3-Audio-2B is a drop-in for LFM2.5-Audio on both slots (50/50, p50 within ~20 ms,
one server instead of two, ASR 36 ms and TTS first PCM 41 ms warm in isolation), a smaller footprint and a cleaner license path, not a latency win.
Did not help: LFM3-1.7B as the brain (below the Gemma SLM score and the 48/50 gate); Q4 quants of either model; Whisper and Lure on this harness.

## Recommendation
Do not change `local_voice_server.py`'s default stack. No draft PR: no arm beat the control. If one-server operation matters,
test LFM3-Audio-2B Q8_0 + Gemma (f1/f2) on replay with the live server, since it ties on latency and correctness.
