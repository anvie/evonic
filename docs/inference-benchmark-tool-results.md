# Evonic P1 — kompresi dan pembacaan hasil tool bertahap

## Ringkasan

Pada 11 pasangan tugas sintetis DeepSeek Pro, total token turun **43,27%**, estimasi biaya turun **51,38%**, dan jawaban benar naik dari **9/11 ke 11/11**. Kedua kegagalan awal berasal dari skenario yang sama ketika data target berada di luar batas 25.000 karakter. Median durasi tugas naik **6,06%**. Sampel ini belum membuktikan kualitas setara pada seluruh workload.

## Pengukuran DeepSeek

[Data per request](../benchmarks/result_pages/deepseek_synthetic.jsonl) berisi metrik, nama fungsi fiktif, dan penilaian otomatis. [Skrip](../scripts/benchmark_result_pages.py) memakai API chat completions, model `deepseek-v4-pro`, thinking aktif, maksimal 2.048 token output per request, maksimal lima request per tugas, tanpa streaming. Pemanggilan tool disimulasikan secara lokal. Semua data, nama fungsi dan schema yang dikirim dibuat khusus untuk eksperimen. Tidak ada trace pengguna atau definisi tool internal yang dikirim.

| Metrik | Sebelum | Sesudah |
|---|---:|---:|
| Tugas | 11 | 11 |
| Request API | 31 | 35 |
| Input | 99.759 | 56.142 |
| Input dibaca dari cache | 44.544 | 33.024 |
| Input tanpa cache hit | 55.215 | 23.118 |
| Hit per token input | 44,65% | 58,82% |
| Request dengan hit | 20/31 (64,52%) | 24/35 (68,57%) |
| Output, termasuk reasoning yang ditagih | 8.229 | 5.116 |
| Total token | 107.988 | 61.258 |
| Estimasi biaya | USD 0,053715 | USD 0,026114 |
| Estimasi biaya per tugas sukses, termasuk biaya kegagalan | USD 0,005968 | USD 0,002374 |
| Median per request | 2,618 dtk | 2,472 dtk |
| Median per tugas | 7,969 dtk | 8,452 dtk |
| Total durasi tugas | 158,252 dtk | 91,446 dtk |
| Pemilihan laporan dan cabang benar | 11/11 | 11/11 |
| Panggilan valid dengan argumen yang sesuai | 20/20 | 24/24 |
| Rangkaian tool wajib selesai | 9/11 | 11/11 |
| Empat kolom data sumber benar¹ | 9/11 | 11/11 |
| Nilai neto sebelum biaya benar | 9/11 | 11/11 |
| Enam kolom jawaban akhir benar | 9/11 | 11/11 |

¹ Empat kolom pertama berisi jumlah unit, harga target, harga pembanding dan zona. Pemeriksaan nilai antara dan hasil akhir mengukur penalaran melalui hasil yang dapat diverifikasi. Token reasoning diteruskan sesuai protokol untuk request lanjutan dalam satu tugas. Isi reasoning tidak disimpan atau dinilai secara subjektif. [DeepSeek Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode/)

Hit dihitung dari `usage.prompt_cache_hit_tokens` dibagi `usage.prompt_tokens` dan dari jumlah request dengan hit positif. Pada semua request, token hit ditambah miss sama dengan input. Rasio hit naik meskipun jumlah absolut token cache yang dibaca berkurang. DeepSeek membutuhkan kecocokan unit prefix yang telah disimpan dan memberi layanan cache secara best effort. Memori KV, eviction, komputasi prefill aktual dan TTFT tidak diukur. [DeepSeek Context Caching](https://api-docs.deepseek.com/guides/kv_cache/)

Seluruh request berlangsung pada 25 Desember 2026 pukul 04 UTC, di luar jam sibuk. Estimasi USD dihitung dari (0,022 × hit + 0,66 × miss + 1,98 × output) / 1.000.000. Tidak ada biaya tulis KV terpisah yang ditambahkan. Total estimasi kedua varian USD 0,079829. Angka ini dihitung dari pemakaian dan tarif publik, tanpa rekonsiliasi tagihan. [DeepSeek Models & Pricing](https://api-docs.deepseek.com/quick_start/pricing/)

### Kontrol terhadap kegagalan baseline

Jika hanya menghitung sembilan pasangan yang berhasil di kedua sisi, total token turun dari 82.386 ke 50.551 (38,64%) dan biaya dari USD 0,031907 ke USD 0,021160 (33,68%). Rasio hit per token naik dari 54,91% ke 59,54%. Median per tugas turun dari 7,493 ke 7,273 detik, tetapi total durasi naik dari 71,319 ke 74,265 detik (4,13%). Output naik dari 3.828 ke 4.118 token. Dua pencarian di bagian tengah memerlukan masing-masing satu request tambahan. Tidak ada bukti percepatan yang konsisten.

| Kasus | Pasangan | Jawaban benar sebelum → sesudah | Perilaku |
|---|---:|---:|---|
| Laporan kecil | 2 | 2 → 2 | Tanpa reference |
| Target di awal | 2 | 2 → 2 | Terlihat di awal pratinjau |
| Target di tengah | 2 | 2 → 2 | Dua pembacaan melalui reference |
| Target di akhir | 2 | 2 → 2 | Terlihat di akhir pratinjau |
| Target melewati batas | 2 | 0 → 2 | Baseline mencapai batas output dua kali, kandidat menemukan target di akhir |
| Tabel berulang | 1 | 1 → 1 | Semua nilai dibaca dari representasi kolom dan baris |

Urutan pertama menjalankan baseline kemudian kandidat untuk lima kasus teks. Urutan kedua menjalankan kandidat kemudian baseline dengan kasus dibalik dan satu kasus tabel tambahan. Data ditetapkan dengan seed yang sama per kasus. Penanda acak di awal pesan system membedakan percobaan, sedangkan prefix dalam satu percobaan dipertahankan. Reuse sebagian pada sisi provider tetap mungkin. Model memilih laporan dari tiga pilihan, mengambil harga dan zona, menghitung perkalian serta pengurangan, memilih fungsi biaya sesuai zona, lalu menambahkan biaya. Jawaban dibandingkan setelah normalisasi spasi. Tes memakai renderer yang sama dengan runtime dan schema pembaca sintetis `slice_report`. Angka berlaku untuk harness ini. Pengujian integrasi loop Evonic dilakukan terpisah dengan executor tiruan.

## Replay lokal

[Skrip replay](../scripts/replay_result_pages.py) membaca hasil dari arsip sesi lokal satu kali per hasil. Kedua jalur memakai filter RTK dan Base64, batas 25.000 karakter, normalisasi kutip dan estimasi `cl100k_base`. Ejaan reference dalam perhitungan offline dinormalisasi dengan seed tetap. Runtime memakai ID acak.

| Metrik | Sebelum | Sesudah |
|---|---:|---:|
| Hasil tool | 12.355 | 12.355 |
| Estimasi token isi hasil | 9.017.905 | 7.289.153 |
| Hasil terkena pemotongan akhir | 227 | 26 |
| Reference baru | 0 | 261 |
| Tabel yang dipadatkan | 0 | 20 |

Penghematan isi hasil sebesar **19,17%**. Sebanyak 94 segmen turn menerima setidaknya satu reference. Ini adalah proyeksi pada arsip mentah yang tersedia. Arsip tidak merekonstruksi seluruh pengaturan agent, status izin, sisa iterasi dan gate. Angka lokal tidak menghitung schema pembaca, pembacaan susulan, pengulangan history, atau output model. Pengukuran API di atas mencakup biaya tersebut di dalam skenario sintetisnya.

## Implementasi dan batas

- [Renderer dan penyimpanan sementara](../backend/result_pages.py) menyimpan teks yang telah disaring dalam objek lokal satu pemanggilan loop. Tidak ada akses berkas melalui reference, kueri lintas sesi, cache global, atau eksekusi ulang perintah. Kapasitas 64 hasil dan 4 MiB untuk objek teks per loop, di luar struktur Python dan salinan UI. Saat penuh, hasil baru memakai jalur lama. Reference lama tetap valid sampai turn berakhir atau konteks direset.
- [Loop agent](../backend/agent_runtime/llm_loop.py) menunggu pemeriksaan injeksi, redaksi, RTK, filter Base64 dan gate hasil. Hasil lengkap yang telah melalui redaksi tetap masuk ke UI, DB dan chatlog. Reader memeriksa guard dan state. [Runtime](../backend/agent_runtime/runtime.py) menyediakan pemeriksaan epoch sesi. Setelah turn, reference kedaluwarsa. Rekonstruksi history tetap memakai kebijakan sebelumnya.
- Pada konfigurasi standar, `bash`, `runpy` dan `web_fetch` dapat menghasilkan pratinjau jika hasil tersaring minimal 10.000 karakter, teks utama minimal 9.000 karakter dan pratinjau paling banyak separuh ukuran awal. Tampilan memuat 1.800 karakter awal dan 900 akhir. Reader `read_tool_result` baru muncul saat dibutuhkan, ditambahkan setelah schema yang tersedia. Satu perubahan schema dapat memutus reuse pada beberapa provider. [Request budget](../backend/agent_runtime/request_budget.py) mempertahankan reference saat harus mengganti pratinjau dengan pesan singkat.
- Gunakan `ref`, offset karakter mulai nol dan `limit` 1–4.096 (default 1.600), atau pencarian literal `find` sampai 256 karakter. `next_offset` bernilai null di akhir. Batas karakter JSON tetap berlaku. Isi yang sudah dihapus oleh filter hulu tidak dapat dipulihkan dari reference.
- Daftar seragam dari `Grep`, `list_tools`, `list_artifacts` dan `kanban_search_tasks` dapat memakai `columns` dan `rows` jika urutan key identik dan ukurannya turun lebih dari 10% terhadap JSON ringkas. Nilai, urutan dan metadata tetap ada. Tool dengan pagination sendiri seperti `read_file` tetap memakai protokol aslinya.
- Error, stderr, respons kontrol, keterbatasan iterasi, benturan nama dan agent yang tidak memenuhi syarat memakai jalur lama. Hasil lama masih dapat terpotong. Tugas yang membutuhkan seluruh bagian tengah mungkin memerlukan beberapa panggilan. Pantau `active_context_projection.result_reference_count`, jumlah panggilan reader, biaya per tugas sukses dan kegagalan pengambilan.
- Fitur aktif secara default. Atur `TOOL_RESULT_PAGING=0` dan mulai ulang proses untuk menonaktifkan pemadatan tabel dan paging. `RTK_NO_COMPRESS=1` juga menonaktifkan keduanya. Tidak ada perubahan pada model atau budget reasoning produksi.

## Validasi dan reproduksi

Sebanyak 491 tes terpilih lulus. Satu tes lama dilewati karena `read_file.toml` tidak tersedia. [Tes khusus](../unit_tests/test_result_pages.py) mencakup rekonstruksi halaman Unicode, akses di tengah, batas memori, pemadatan tabel, otorisasi, pergantian sesi, reset epoch dan stabilitas schema. [Filter Base64](../backend/token_compressor/base64_filter.py) kini menjaga escape JSON sebelum blob. Dua kegagalan tes lama direproduksi pada kode awal. Pemeriksaan format RIFF kini membedakan WebP dan WAV, sedangkan tes filter cat menguji batas 8.000 karakter yang dikonfigurasi.

Perintah lokal dari root repositori berikut tidak memanggil model.

```sh
.venv/bin/python scripts/replay_result_pages.py
.venv/bin/python scripts/replay_result_pages.py --candidate
.venv/bin/python scripts/benchmark_result_pages.py --summary
.venv/bin/python -m pytest -q unit_tests/test_result_pages.py backend/token_compressor/tests
```

Untuk reproduksi berbayar, sediakan `DEEPSEEK_API_KEY` melalui environment. Setiap perintah live berikut mengirim maksimal 30 request sintetis ke DeepSeek. Skrip melaporkan nilai agregat per tugas dan penggunaan per request. Tarif ringkasan dapat diubah melalui `--rates`.

```sh
out=$(mktemp)
.venv/bin/python scripts/benchmark_result_pages.py --live --run 1 --case 0 --case 1 --case 2 --case 3 --case 4 >> "$out"
.venv/bin/python scripts/benchmark_result_pages.py --live --candidate --run 1 --case 0 --case 1 --case 2 --case 3 --case 4 >> "$out"
.venv/bin/python scripts/benchmark_result_pages.py --live --candidate --run 2 --case 5 --case 4 --case 3 --case 2 --case 1 --case 0 >> "$out"
.venv/bin/python scripts/benchmark_result_pages.py --live --run 2 --case 5 --case 4 --case 3 --case 2 --case 1 --case 0 >> "$out"
.venv/bin/python scripts/benchmark_result_pages.py --summary "$out"
```
