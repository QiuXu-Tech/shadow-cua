# Shadow-CUA v3.0 Apex Verified Benchmark Results

- **Timestamp (UTC):** 2026-12-25T18:47:11.812972+00:00
- **Platform:** Windows (`win32`), Python `3.12.10`
- **Native Binary:** `crates/shadow-native/target/release/shadow-native.exe`
- **Capture Backends Used:** `{'wgc': 21}`

## 1. Zero-Interference Proof

| Check | Result | Detail |
| --- | --- | --- |
| Static Forbidden-API Scan | **PASS** | 41 `.rs`/`.py` files scanned, **0** forbidden code hits |
| Per-Action RPC/CDP Audit | **PASS** | 230 audited actions: 0 focus steals, 0 clipboard mutations |
| Win32 500 Hz Sentinel | **PASS** | 3427 samples @ 421.0 Hz: 0 focus steals, 0 clipboard mutations, 864 cursor moves |
| CDP 500 Hz Sentinel | **PASS** | 1333 samples @ 433.2 Hz: 0 focus steals, 0 clipboard mutations, 0 cursor moves |
| Orphan Process Check | **PASS** | 0 lingering processes |

## 2. Latency Benchmarks (ms)

| Operation | N | p50 | p95 | mean | min | max |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Win32 capture (cold) | 1 | 300.63 | 300.63 | 300.63 | 300.63 | 300.63 |
| Win32 capture (hot cached) | 20 | 10.44 | 11.78 | 10.60 | 8.90 | 11.80 |
| Win32 fast tree extract (`win32_fast`) | 15 | 2.40 | 3.61 | 2.50 | 1.62 | 3.68 |
| Win32 UIA tree extract (`uia`) | 15 | 134.99 | 297.49 | 167.05 | 124.93 | 471.88 |
| UIA native action (`invoke`) | 10 | 23.28 | 31.82 | 24.52 | 18.04 | 33.03 |
| Win32 `bg_input` (`click`) | 10 | 0.75 | 1.51 | 0.87 | 0.30 | 1.58 |
| WinRT OCR full (occluded, `auto`) | 5 | 83.25 | 99.71 | 86.79 | 79.78 | 102.74 |
| WinRT OCR full (occluded, `en-US`) | 5 | 19.72 | 21.15 | 19.89 | 18.73 | 21.28 |
| WinRT OCR cropped (occluded) | 5 | 30.92 | 31.85 | 31.06 | 30.08 | 31.90 |
| Template match 1280x720 (3 scales, NumPy) | 5 | 27.75 | 32.73 | 28.84 | 26.64 | 33.71 |
| CDP hot screencast read | 20 | 0.00 | 0.00 | 0.00 | 0.00 | 0.01 |
| CDP DOM/AX observe | 15 | 1.95 | 3.35 | 2.16 | 1.56 | 5.41 |
| CDP click (`verify=False`) | 10 | 9.98 | 11.40 | 9.86 | 7.36 | 12.04 |
| CDP click (`verify=True`) | 10 | 16.34 | 31.45 | 20.81 | 14.08 | 32.08 |
| CDP type_text | 10 | 11.43 | 18.68 | 12.42 | 6.90 | 19.18 |
| SoM overlay render | 15 | 15.52 | 17.65 | 15.41 | 12.67 | 17.65 |
| Triple-Anchor local ground | 30 | 0.36 | 0.51 | 0.33 | 0.00 | 0.52 |
| Full loop Win32 (`obs->gnd->act->settle`) | 10 | 121.90 | 138.35 | 124.33 | 115.32 | 141.35 |
| Full loop CDP (`obs->gnd->act`) | 10 | 30.39 | 33.74 | 28.88 | 20.94 | 34.76 |
| Health report (cold) | 1 | 719.36 | 719.36 | 719.36 | 719.36 | 719.36 |
| Health report (warm cache) | 5 | 0.00 | 0.01 | 0.00 | 0.00 | 0.01 |

- **SoM manifest size:** `924` chars
- **OCR word count:** `57` full (`auto`) / `53` full (`en-US`) / `7` cropped

## 3. Ground-Truth Accuracy Benchmarks

| Suite | Passed | Total | Accuracy | Status |
| --- | ---: | ---: | ---: | --- |
| Occluded Native Win32 (`fixture_win32_app.py`) | 32 | 32 | **100.00%** | PASS |
| Rich CDP Web App (`fixture_web_app.html`) | 28 | 28 | **100.00%** | PASS |
