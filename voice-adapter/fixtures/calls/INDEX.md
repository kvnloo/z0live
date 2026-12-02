# Live call regression fixtures

Every real call (a trace of 50 or more events) in `~/.local/share/z0live/voice-traces` -> its scrambled fixture -> its test. Transcripts stay off GitHub: every word the floor never reads is made up (bench/take_fixture.py). Regenerate with `python bench/take_fixture.py calls`; the coverage check is `python bench/take_fixture.py check` (or test_call_regressions.py).

Test: `python -m pytest test_call_regressions.py -k <id>`. Counts are what the replay shows today and what the test pins (a call may get no worse): lost = answers the phone never heard, promised = hand-off lines that promised work early, dup = duplicate finals, held = requests with no own answer.

| trace | fixture | test | events | asks | lost | promised | dup | held |
|---|---|---|---|---|---|---|---|---|
| 2026-11-19/210508-hermes-subscription-82b13b63c9314758850e97ad37814d27.jsonl | fixtures/calls/2026-11-19-210508-82b13b63.jsonl.gz | test_call_regressions.py::test_call_2026_11_19_210508_82b13b63 | 3087 | 9 | 2 | 0 | 0 | 4 |
| 2026-11-19/211722-hermes-subscription-9f473beeecec46dab085c4e967be074b.jsonl | fixtures/calls/2026-11-19-211722-9f473bee.jsonl.gz | test_call_regressions.py::test_call_2026_11_19_211722_9f473bee | 737 | 3 | 2 | 0 | 0 | 0 |
| 2026-11-20/092450-hermes-subscription-81fd04bef8e644d3b73b396b9865119c.jsonl | fixtures/calls/2026-11-20-092450-81fd04be.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_092450_81fd04be | 351 | 1 | 1 | 0 | 0 | 0 |
| 2026-11-20/092624-hermes-subscription-82b58cf53eaf47a391773f07d65144dc.jsonl | fixtures/calls/2026-11-20-092624-82b58cf5.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_092624_82b58cf5 | 4748 | 8 | 4 | 2 | 0 | 1 |
| 2026-11-20/094332-hermes-subscription-51853de634254416a745b916c326dcb4.jsonl | fixtures/calls/2026-11-20-094332-51853de6.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_094332_51853de6 | 12990 | 31 | 10 | 9 | 1 | 13 |
| 2026-11-20/101356-hermes-subscription-cf6bd55c3fce4219966d11520a8645f7.jsonl | fixtures/calls/2026-11-20-101356-cf6bd55c.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_101356_cf6bd55c | 1481 | 3 | 3 | 0 | 0 | 0 |
| 2026-11-20/101859-hermes-subscription-d81b22076c374d6e83f0da954bfb7719.jsonl | fixtures/calls/2026-11-20-101859-d81b2207.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_101859_d81b2207 | 130 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-20/102752-hermes-subscription-3ea643baf8cf46e999345ae1931a22bc.jsonl | fixtures/calls/2026-11-20-102752-3ea643ba.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_102752_3ea643ba | 9536 | 22 | 15 | 0 | 0 | 7 |
| 2026-11-20/105830-hermes-subscription-c921ea1b739246af9f4fbc7c4ff9f577.jsonl | fixtures/calls/2026-11-20-105830-c921ea1b.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_105830_c921ea1b | 8221 | 21 | 11 | 2 | 0 | 7 |
| 2026-11-20/112841-hermes-subscription-06d1df80279a4460bafd0156d05eae1a.jsonl | fixtures/calls/2026-11-20-112841-06d1df80.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_112841_06d1df80 | 1461 | 5 | 3 | 0 | 0 | 2 |
| 2026-11-20/113507-hermes-subscription-f8191117b994469db2a377c936cedf15.jsonl | fixtures/calls/2026-11-20-113507-f8191117.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_113507_f8191117 | 3021 | 4 | 0 | 0 | 3 | 1 |
| 2026-11-20/114700-hermes-subscription-8f8e2b63c1ff40babb03b13052f5153b.jsonl | fixtures/calls/2026-11-20-114700-8f8e2b63.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_114700_8f8e2b63 | 6446 | 12 | 2 | 1 | 2 | 2 |
| 2026-11-20/121033-hermes-subscription-0868d10c13284c859880c7ec9cf7e3d2.jsonl | fixtures/calls/2026-11-20-121033-0868d10c.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_121033_0868d10c | 2567 | 3 | 1 | 0 | 1 | 0 |
| 2026-11-20/151704-hermes-subscription-257f7823096d49118ec58ec078fd9035.jsonl | fixtures/calls/2026-11-20-151704-257f7823.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_151704_257f7823 | 2097 | 2 | 0 | 0 | 0 | 0 |
| 2026-11-20/173026-hermes-subscription-0503763b89244e4cb520aa550ec71352.jsonl | fixtures/calls/2026-11-20-173026-0503763b.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_173026_0503763b | 972 | 3 | 0 | 0 | 2 | 0 |
| 2026-11-20/181920-hermes-subscription-cb065237d878488288c968e4461e33ee.jsonl | fixtures/calls/2026-11-20-181920-cb065237.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_181920_cb065237 | 3129 | 6 | 1 | 0 | 2 | 0 |
| 2026-11-20/192531-hermes-subscription-4b9fa65749ea45fe86fae0ff097fd9b9.jsonl | fixtures/calls/2026-11-20-192531-4b9fa657.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_192531_4b9fa657 | 914 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-20/192702-hermes-subscription-c28e78aef20f4ab78a1faec9f2c8f90d.jsonl | fixtures/calls/2026-11-20-192702-c28e78ae.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_192702_c28e78ae | 2117 | 3 | 0 | 0 | 1 | 0 |
| 2026-11-20/195420-hermes-subscription-1f74328170f34e53b1fb65306a789c4d.jsonl | fixtures/calls/2026-11-20-195420-1f743281.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_195420_1f743281 | 64 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-20/200837-hermes-subscription-4204356978d549379108b53abee70ae1.jsonl | fixtures/calls/2026-11-20-200837-42043569.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_200837_42043569 | 474 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-20/205504-hermes-subscription-d0b350f8661d4139b059a40459a9bdda.jsonl | fixtures/calls/2026-11-20-205504-d0b350f8.jsonl.gz | test_call_regressions.py::test_call_2026_11_20_205504_d0b350f8 | 1859 | 7 | 1 | 0 | 3 | 0 |
| 2026-11-21/024338-hermes-subscription-ff112a627df14ccbae56ada88637a222.jsonl | fixtures/calls/2026-11-21-024338-ff112a62.jsonl.gz | test_call_regressions.py::test_call_2026_11_21_024338_ff112a62 | 54 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-21/235508-hermes-subscription-a190cd57c04148c2b263dbf1410b1fe7.jsonl | fixtures/calls/2026-11-21-235508-a190cd57.jsonl.gz | test_call_regressions.py::test_call_2026_11_21_235508_a190cd57 | 527 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-21/235745-hermes-subscription-4bdb9fb627754dad9325074d2e840d01.jsonl | fixtures/calls/2026-11-21-235745-4bdb9fb6.jsonl.gz | test_call_regressions.py::test_call_2026_11_21_235745_4bdb9fb6 | 213 | 1 | 0 | 0 | 0 | 0 |
| 2026-11-22/014145-hermes-subscription-94a2a298ef5a4a1697a9a8801cc59dd6.jsonl | fixtures/calls/2026-11-22-014145-94a2a298.jsonl.gz | test_call_regressions.py::test_call_2026_11_22_014145_94a2a298 | 822 | 2 | 0 | 0 | 0 | 0 |
| 2026-11-22/023222-hermes-subscription-bea70c9c2df64c658763e9ebeaeabb83.jsonl | fixtures/calls/2026-11-22-023222-bea70c9c.jsonl.gz | test_call_regressions.py::test_call_2026_11_22_023222_bea70c9c | 532 | 2 | 1 | 0 | 0 | 0 |
| 2026-11-25/102901-hermes-subscription-d91a2cda3a3b41879b46edb33c2357e8.jsonl | fixtures/calls/2026-11-25-102901-d91a2cda.jsonl.gz | test_call_regressions.py::test_call_2026_11_25_102901_d91a2cda | 2627 | 11 | 3 | 0 | 0 | 0 |
| 2026-11-25/104225-hermes-subscription-4a577744c5dd4eb39e1d47da08413ae3.jsonl | fixtures/calls/2026-11-25-104225-4a577744.jsonl.gz | test_call_regressions.py::test_call_2026_11_25_104225_4a577744 | 368 | 1 | 0 | 0 | 0 | 0 |
| 2026-11-27/112025-hermes-subscription-db5e7d6de8ca4300954ed3ab86752920.jsonl | fixtures/calls/2026-11-27-112025-db5e7d6d.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_112025_db5e7d6d | 677 | 3 | 3 | 0 | 0 | 0 |
| 2026-11-27/114034-hermes-subscription-c41620faa65044e8b1271413be2ad2cf.jsonl | fixtures/calls/2026-11-27-114034-c41620fa.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_114034_c41620fa | 336 | 1 | 0 | 0 | 0 | 0 |
| 2026-11-27/120608-hermes-subscription-b791819ddd3f4dea968b9dd3822fc4cb.jsonl | fixtures/calls/2026-11-27-120608-b791819d.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_120608_b791819d | 3220 | 7 | 2 | 2 | 0 | 0 |
| 2026-11-27/121336-hermes-subscription-088b554400074cf686e93d4c81f247e3.jsonl | fixtures/calls/2026-11-27-121336-088b5544.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_121336_088b5544 | 8543 | 23 | 10 | 1 | 0 | 0 |
| 2026-11-27/125307-hermes-subscription-d9012d4c8ad94484a1699b44efbbdafb.jsonl | fixtures/calls/2026-11-27-125307-d9012d4c.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_125307_d9012d4c | 2999 | 6 | 1 | 0 | 0 | 0 |
| 2026-11-27/151238-hermes-subscription-b2d7a1ef928744158f6d306f813f8cd1.jsonl | fixtures/calls/2026-11-27-151238-b2d7a1ef.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_151238_b2d7a1ef | 56 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-27/151433-hermes-subscription-a0b47480225b482aa144bdf541e8149b.jsonl | fixtures/calls/2026-11-27-151433-a0b47480.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_151433_a0b47480 | 15353 | 34 | 19 | 6 | 0 | 0 |
| 2026-11-27/194117-hermes-subscription-643feace04604921b3752f170a27e050.jsonl | fixtures/calls/2026-11-27-194117-643feace.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_194117_643feace | 197 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-27/234207-hermes-subscription-abed59ade6d74903b12d35129988e0b9.jsonl | fixtures/calls/2026-11-27-234207-abed59ad.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_234207_abed59ad | 70 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-27/234227-hermes-subscription-dd80ddd5350e4d919d36868dc3cb7d02.jsonl | fixtures/calls/2026-11-27-234227-dd80ddd5.jsonl.gz | test_call_regressions.py::test_call_2026_11_27_234227_dd80ddd5 | 7309 | 17 | 2 | 0 | 0 | 0 |
| 2026-11-28/101517-hermes-subscription-4ca98e1b338d470292e36ea1908f1674.jsonl | fixtures/calls/2026-11-28-101517-4ca98e1b.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_101517_4ca98e1b | 629 | 3 | 3 | 0 | 0 | 0 |
| 2026-11-28/121809-hermes-subscription-80c4b5fc2c4b48af974cf8292597d08d.jsonl | fixtures/calls/2026-11-28-121809-80c4b5fc.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_121809_80c4b5fc | 6610 | 21 | 9 | 0 | 0 | 0 |
| 2026-11-28/123135-hermes-subscription-634c20614e124f1397129c306a918715.jsonl | fixtures/calls/2026-11-28-123135-634c2061.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_123135_634c2061 | 10994 | 27 | 9 | 2 | 0 | 0 |
| 2026-11-28/130447-hermes-subscription-33c6b45524e748be886ee3508a28d015.jsonl | fixtures/calls/2026-11-28-130447-33c6b455.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_130447_33c6b455 | 1962 | 3 | 2 | 0 | 0 | 0 |
| 2026-11-28/130941-hermes-subscription-da8ec4ef8367434da5f103e6a0c6241d.jsonl | fixtures/calls/2026-11-28-130941-da8ec4ef.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_130941_da8ec4ef | 7613 | 16 | 5 | 1 | 0 | 0 |
| 2026-11-28/132510-hermes-subscription-38c13b7fd9f840b981d9b5a8ea4a31c6.jsonl | fixtures/calls/2026-11-28-132510-38c13b7f.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_132510_38c13b7f | 782 | 4 | 1 | 0 | 0 | 0 |
| 2026-11-28/133944-hermes-subscription-2422190129e5411ead2c54f2392bf8fd.jsonl | fixtures/calls/2026-11-28-133944-24221901.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_133944_24221901 | 8377 | 17 | 3 | 1 | 0 | 0 |
| 2026-11-28/150415-hermes-subscription-12c0460a759343508aa81d5a79136f3a.jsonl | fixtures/calls/2026-11-28-150415-12c0460a.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_150415_12c0460a | 2800 | 4 | 2 | 0 | 0 | 0 |
| 2026-11-28/161439-hermes-subscription-cd5e9ae2ab4842c8bda3414b8e604539.jsonl | fixtures/calls/2026-11-28-161439-cd5e9ae2.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_161439_cd5e9ae2 | 318 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-28/161658-hermes-subscription-928a6c284bd348e9a76bb7a94975cb04.jsonl | fixtures/calls/2026-11-28-161658-928a6c28.jsonl.gz | test_call_regressions.py::test_call_2026_11_28_161658_928a6c28 | 1174 | 4 | 4 | 0 | 0 | 0 |
| 2026-11-29/095851-hermes-subscription-840d531b8c594c51aebf0a5174ec3c18.jsonl | fixtures/calls/2026-11-29-095851-840d531b.jsonl.gz | test_call_regressions.py::test_call_2026_11_29_095851_840d531b | 238 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-29/095958-hermes-subscription-bdf9e2a1bf1c44daa7d90939a8c13cf8.jsonl | fixtures/calls/2026-11-29-095958-bdf9e2a1.jsonl.gz | test_call_regressions.py::test_call_2026_11_29_095958_bdf9e2a1 | 1848 | 4 | 2 | 0 | 0 | 0 |
| 2026-11-29/100802-hermes-subscription-9d4c28b5a96a4c039de78605baad15c6.jsonl | fixtures/calls/2026-11-29-100802-9d4c28b5.jsonl.gz | test_call_regressions.py::test_call_2026_11_29_100802_9d4c28b5 | 3701 | 9 | 5 | 0 | 0 | 0 |
| 2026-11-29/104430-hermes-subscription-ae4a038e345a4b77b4da1b75d1e126e5.jsonl | fixtures/calls/2026-11-29-104430-ae4a038e.jsonl.gz | test_call_regressions.py::test_call_2026_11_29_104430_ae4a038e | 968 | 4 | 2 | 1 | 0 | 0 |
| 2026-11-29/104708-hermes-subscription-b7ceba31a0b0440ea918c871b0a5f081.jsonl | fixtures/calls/2026-11-29-104708-b7ceba31.jsonl.gz | test_call_regressions.py::test_call_2026_11_29_104708_b7ceba31 | 164 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-29/112522-hermes-subscription-41313c3277864b25aeada989cb4851cb.jsonl | fixtures/calls/2026-11-29-112522-41313c32.jsonl.gz | test_call_regressions.py::test_call_2026_11_29_112522_41313c32 | 163 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-29/120012-hermes-subscription-38e0af8dd351439eaa0f9039033f2f3d.jsonl | fixtures/calls/2026-11-29-120012-38e0af8d.jsonl.gz | test_call_regressions.py::test_call_2026_11_29_120012_38e0af8d | 2171 | 7 | 1 | 0 | 0 | 0 |
| 2026-11-30/123234-hermes-subscription-27d76a8a6a724f00bb5c99899f54cfce.jsonl | fixtures/calls/2026-11-30-123234-27d76a8a.jsonl.gz | test_call_regressions.py::test_call_2026_11_30_123234_27d76a8a | 8372 | 24 | 13 | 4 | 0 | 0 |
| 2026-11-30/141403-hermes-subscription-fe9c64740f484fe7a9c46b9c996fb401.jsonl | fixtures/calls/2026-11-30-141403-fe9c6474.jsonl.gz | test_call_regressions.py::test_call_2026_11_30_141403_fe9c6474 | 78 | 0 | 0 | 0 | 0 | 0 |
| 2026-11-30/210456-hermes-subscription-0988afa8c35c4dfabe12cf4d12f2d06e.jsonl | fixtures/calls/2026-11-30-210456-0988afa8.jsonl.gz | test_call_regressions.py::test_call_2026_11_30_210456_0988afa8 | 18225 | 41 | 11 | 1 | 0 | 0 |
| 2026-11-30/223859-hermes-subscription-edb0a56fad584517ada7d9cb8008b8cb.jsonl | fixtures/calls/2026-11-30-223859-edb0a56f.jsonl.gz | test_call_regressions.py::test_call_2026_11_30_223859_edb0a56f | 1464 | 7 | 3 | 2 | 0 | 0 |
| 2026-12-02/150627-hermes-subscription-87af8cf994b647e8a764773c8192737a.jsonl | fixtures/calls/2026-12-02-150627-87af8cf9.jsonl.gz | test_call_regressions.py::test_call_2026_12_02_150627_87af8cf9 | 1131 | 3 | 2 | 0 | 0 | 0 |
| 2026-12-02/150903-hermes-subscription-18443c80f6f24b19ae6ae624b2595bf2.jsonl | fixtures/calls/2026-12-02-150903-18443c80.jsonl.gz | test_call_regressions.py::test_call_2026_12_02_150903_18443c80 | 276 | 0 | 0 | 0 | 0 | 0 |

## Short and aborted sessions

One parametrized test (`test_short_session_*`) replays the smallest session of each shape; the check flags any shape not listed here.

| shape | sessions | fixture | cut from |
|---|---|---|---|
| no-rx+delegation | 950 | fixtures/calls/short-no-rx+delegation.jsonl.gz | 2026-11-23/161304-hermes-subscription-9b94546e68a64eeaa272d91ff9ea4026.jsonl |
| no-rx+no-delegation | 5 | fixtures/calls/short-no-rx+no-delegation.jsonl.gz | 2026-11-29/104312-hermes-subscription-2ef9d2cd4dc847809fe5845fc7609596.jsonl |
| rx+delegation | 96 | fixtures/calls/short-rx+delegation.jsonl.gz | 2026-11-23/161248-hermes-subscription-bbb5d6cd8adb450ba6051c1225cbfe89.jsonl |
| rx+no-delegation | 543 | fixtures/calls/short-rx+no-delegation.jsonl.gz | 2026-11-23/161259-hermes-subscription-8a337fead69448778dfee7905929580d.jsonl |
