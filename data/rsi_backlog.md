# Kiri Autonomous RSI Backlog

- [#1] **[OPEN | P8 | x5]** Harden Arena VULNERABLE target: core/brain.py (`arena_probe`; files: `core/brain.py`)
  - Red-Team Arena flagged 'core/brain.py' (VULNERABLE, probe_passed=False): Automated proof probe failed: Traceback (most recent call last):
  File "C:\Users\hp\AppData\Local\Temp\tmpna6h1d97.py", line 3, in <module>; Reading the target and its context first.
<<<
- [#2] **[OPEN | P8 | x1]** Harden Arena VULNERABLE target: pytest run against repository root; expect exit code 0 (`arena_probe`; files: `auto`)
  - Red-Team Arena flagged 'pytest run against repository root; expect exit code 0' (VULNERABLE, probe_passed=False): Automated proof probe failed: Proof probe timed out after 8.0s; Starting with reconnaissance: repo layout, test discovery, and a baseline pytest r
