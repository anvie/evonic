# Evonic P0 — reuse lintas turn dan stabilitas Agent State

## Kesimpulan

Pada uji berpasangan dengan reasoning aktif, input yang dibaca dari cache DeepSeek meningkat dari 0 menjadi 2.816 token. Kedua hit terjadi saat hanya jam pada system yang berubah. Ketika mode dan status tugas berubah, hit tetap nol. Akurasi jawaban akhir tidak turun pada sampel ini. Jumlah kasus terlalu kecil untuk menyimpulkan kesetaraan kualitas pada seluruh workload. Median durasi request naik.

## Perubahan yang diuji

Baseline P0 adalah kondisi sesudah patch awal dalam [audit](inference-audit.md), saat jam otomatis sudah berada di akhir prompt dasar tetapi masih mendahului Agent State, skill dan identitas. Kandidat mempertahankan peran system untuk semua blok tersebut dan seluruh pasangan assistant/tool.

- [Perakitan request](../backend/turn_prefix.py) memakai prompt dasar, skill aktif, sisa system awal termasuk identitas, state terkini lalu jam otomatis. Jam inline tetap pada posisi pilihan pengguna. System tambahan setelah awal percakapan tetap mengikuti normalisasi adapter.
- [Loop](../backend/agent_runtime/llm_loop.py) membuat snapshot sebelum proyeksi dan perhitungan budget. Tidak ada pencarian dan penimpaan instruksi berdasarkan kemunculan judul di KB. Instruksi skill tidak ditulis ke riwayat kanonik. State dirender ulang tiap iterasi termasuk mode, plan, goal, CMP, status, peringatan stale dan batasan tool. [AgentState](../backend/agent_state.py) mengurutkan namespace saat ditampilkan tanpa mengurutkan tugas atau mengubah guard.
- [Prefetch](../backend/agent_runtime/prefetch.py) memeriksa agen eksekutor, pemilik DB, sesi, pengguna, kanal, workplace dan pengaturan waktu selain epoch, watermark dan TTL. Variabel sistem terinjeksi melewati prefetch. [Runtime](../backend/agent_runtime/runtime.py) menambahkan konteks kanal, delegasi dan identitas sekali pada jalur bersama dan mengambil jam saat turn dimulai.
- [Penyimpanan](../models/chat.py) hanya memulihkan state dari sesi yang sama, termasuk baris legacy dengan ID yang cocok. Data lama tanpa bukti pemilik tetap di DB dan tidak lagi disalin ke sesi baru. [Endpoint state](../routes/agents.py) mengikuti aturan yang sama untuk query sesi. Fallback model global dibaca terpisah. Session state, termasuk pada delegasi, menggunakan DB pemilik sesi.
- Tidak ada penyimpanan prompt/KV baru di sisi Evonic, pengiriman ID sesi ke provider untuk routing, pengurangan budget reasoning produksi atau perubahan konfigurasi model/server.

## Uji live

API resmi DeepSeek, model `deepseek-v4-pro`, `thinking.type=enabled`, nonstream. Endpoint llama.cpp yang dikonfigurasi tidak terjangkau. Saat pengujian API tidak mencantumkan alias default `deepseek-v4-flash`. Model Pro yang sudah dikonfigurasi dipakai pada kedua sisi. Hanya data sintetis dikirim, tanpa isi trace lokal. Endpoint mengelola KV sendiri. [Dokumentasi cache DeepSeek](https://api-docs.deepseek.com/guides/kv_cache/)

Dua sesi A dan B memakai katalog 100 produk dengan harga berbeda, kode pengguna berbeda dan tiga turn. Setiap pertanyaan memerlukan pemilihan dua harga, perkalian, penjumlahan, pengurangan, pembacaan kode, waktu, mode dan status tugas. Exact match setelah trim. Skenario kedua mempertahankan state dan mengubah waktu, skenario ketiga juga mengubah plan menjadi execute serta pending menjadi done. Riwayat diisi jawaban acuan agar kegagalan satu turn tidak mencemari perbandingan berikutnya. Ini menguji inferensi pada payload hasil perakitan, bukan keseluruhan eksekusi tool di server produksi.

### Uji utama dengan batas output 3.072 token

Urutan baseline A, kandidat B, kandidat A, baseline B. Penanda awal berbeda per varian dan sesi untuk menghindari reuse antarvarian. Angka hit memakai `usage.prompt_cache_hit_tokens`. Waktu adalah durasi POST termasuk jaringan, tanpa jeda 3 detik antar-request. Tanda — pada TTFT berarti tidak diukur.

| Metrik | Sebelum | Sesudah |
|---|---:|---:|
| Request | 6 | 6 |
| Input logis | 9.388 | 9.385 |
| Cached input | 0 | 2.816 |
| Input tanpa read | 9.388 | 6.569 |
| Hit per request | 0/6 | 2/6 |
| Hit per token | 0% | 30,01% |
| Output termasuk reasoning | 5.001 | 4.281 |
| Jawaban tepat | 5/6 | 6/6 |
| Terpotong karena length | 1 | 0 |
| Kode sesi lain di jawaban | 0 | 0 |
| Median durasi POST | 8,13 dtk | 9,08 dtk |
| Jumlah durasi POST | 77,00 dtk | 63,75 dtk |
| TTFT, waktu prefill dan byte KV | — | — |

| Sesi dan turn | Input sebelum / sesudah | Read sebelum / sesudah | Output sebelum / sesudah | Detik sebelum / sesudah | Tepat sebelum / sesudah |
|---|---:|---:|---:|---:|---|
| A1 | 1.506 / 1.505 | 0 / 0 | 146 / 157 | 2,78 / 2,36 | Ya / Ya |
| A2 | 1.571 / 1.570 | 0 / 1.408 | 528 / 740 | 7,77 / 10,99 | Ya / Ya |
| A3 | 1.617 / 1.616 | 0 / 0 | 3.072 / 409 | 46,33 / 7,17 | Length / Ya |
| B1 | 1.506 / 1.506 | 0 / 0 | 183 / 144 | 2,60 / 2,66 | Ya / Ya |
| B2 | 1.571 / 1.571 | 0 / 1.408 | 549 / 1.101 | 9,03 / 16,55 | Ya / Ya |
| B3 | 1.617 / 1.617 | 0 / 0 | 523 / 1.730 | 8,49 / 24,02 | Ya / Ya |

Perbedaan tiga input logis dapat timbul dari tokenisasi penanda uji. Penurunan input tanpa read terutama berasal dari penggunaan ulang prefix. Total waktu sangat dipengaruhi satu baseline yang mencapai batas output. Waktu dan panjang reasoning bervariasi. Tidak ada bukti bahwa patch mempercepat decode atau mengurangi tagihan bersih. Bila tarif diketahui, manfaat input untuk jumlah read tersebut adalah `2816 × (tarif_input_biasa − tarif_read) / 1.000.000` untuk tarif per juta, sebelum perubahan lain.

### Pilot dengan batas output 1.024 token

Sebelum uji utama, enam request per varian dijalankan tanpa penanda varian tambahan, baseline dahulu. Keduanya memakai 9.364 input dan menjawab 5/6 tepat. Satu kegagalan per varian mencapai 1.024 output. Kode sesi asing tidak muncul. Read 0 → 2.816, output 3.043 → 3.198, total durasi 44,48 → 52,53 detik. Batas uji utama dinaikkan pada kedua sisi karena pemotongan ini. Secara keseluruhan ada 24 request live berbayar di dua pengujian. Jangan menyamakan pengulangan kasus yang sama dengan tugas independen tambahan.

## Replay lokal

| Prefix identik cl100k_base | Sebelum | Sesudah |
|---|---:|---:|
| Sintetis, jam berubah | 43 | 1.353 |
| Sintetis, jam dan state berubah | 43 | 1.259 |
| Rekonstruksi historis, median | 3.230 | 4.401 |
| Rekonstruksi historis, p95 | 3.296 | 7.472 |

Untuk kedua sesi sintetis, panjang system tetap 1.364, 1.364 dan 1.347 token. Replay historis memakai 1.724 dari 1.727 pasangan dengan perubahan jam saja pada pesan pertama dan tool sama. Filter membutuhkan tepat satu jam otomatis dan satu heading Agent State yang berurutan. Karena arsip menggabungkan system, estimasi baseline menempatkan jam sebelum heading dan kandidat di akhir teks system. Ini hanya simulasi dampak posisi jam. Tidak ada hit server yang diturunkan dari panjang prefix lokal.

## Pemeriksaan regresi dan batas isolasi

419 tes terarah dan 6 subtes lulus. Sebanyak 418 tes dijalankan bersama, satu tes fallback HTTP menggunakan server tiruan loopback dijalankan terpisah karena pembatasan sandbox. Cakupan meliputi state, pergantian sesi, pemilik DB lintas agen, chat/state, legacy, clear, epoch, prefetch, skill unload, tool pairing, goal, CMP, budget, fallback dan template provider. Lihat [tes prefix](../unit_tests/test_turn_prefix.py) dan [tes loop berselang-seling](../unit_tests/test_skill_session_persistence.py).

Tes kode sesi mendeteksi kebocoran yang terlihat pada jawaban sintetis. Itu tidak memeriksa memori internal provider. Tidak ada pembersihan otomatis baris lama yang sudah telanjur disalin ke session_state oleh versi lama karena asalnya tidak dapat dibedakan dengan pasti. Baris global lama tanpa pemilik perlu ditinjau sebelum pemulihan manual bila mengandung rencana yang masih diperlukan.

## Reproduksi

```bash
.venv/bin/python scripts/benchmark_turn_prefix.py
.venv/bin/python scripts/audit_inference.py --baseline
.venv/bin/python -m pytest -q unit_tests/test_turn_prefix.py unit_tests/test_skill_session_persistence.py
```

Untuk pengulangan berbayar, `scripts/benchmark_turn_prefix.py --live` memerlukan `DEEPSEEK_API_KEY` di environment dan mengirim 12 request sintetis ke DeepSeek. Versi skrip menambahkan nonce per run di depan penanda XA/YB/YA/XB agar hasil lama tidak ikut hangat. Hal ini bisa mengubah beberapa token terhadap tabel. Tidak ada mode live otomatis.

Sebelum rollout luas, lakukan canary per endpoint pada kasus tool berat, perubahan state, penulisan kode, long-context recall dan konkurensi. Pantau hit berdasarkan token per turn, tingkat sukses, biaya per sukses, p95 TTFT dan request yang kehabisan output. Ulangi pengujian khusus llama.cpp ketika server tersedia. Perubahan state yang nyata tetap harus terlihat segera meski reuse gagal.
