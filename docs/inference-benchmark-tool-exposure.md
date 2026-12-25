# Evonic P1 — selective tool exposure

**Hasil replay lokal** — estimasi input khusus schema berkurang 7.533.542 token (9,40%) pada 14.025 request. Seluruh 10.793 panggilan historis yang semula memiliki schema langsung tetap memilikinya. Frekuensi perubahan daftar schema sama dengan baseline. Pengukuran ini belum membuktikan hit KV, penurunan tagihan atau kesetaraan kualitas jawaban model.

## Perubahan runtime

[Loop agent](../backend/agent_runtime/llm_loop.py) memilih tampilan setelah katalog, skill sesi, dan instruksi awal tersedia, sebelum proyeksi konteks dan perhitungan budget. [ToolExposure](../backend/tool_exposure.py) hanya menyimpan nama, urutan dan katalog penemuan selama satu turn. Definisi fungsi dibaca dari daftar terkini. Tidak ada penyimpanan prompt atau KV baru. Katalog terurut berdasarkan nama fungsi, sedangkan urutan properti, deskripsi, enum dan constraint pada setiap schema asli tetap utuh.

- Berlaku secara default untuk agent utama dengan built-in aktif, minimal 4 iterasi, minimal 16 tool dan setidaknya 3 kandidat yang bisa ditunda. Jika hanya tersisa satu atau nol setelah pemeriksaan kebutuhan awal, gunakan jalur lama. Ambang ini adalah pilihan desain konservatif. Explorer, sub-agent, nama ganda, benturan nama loader dan katalog kecil memakai jalur lama.
- Hanya `cleanup_attachments`, `portal_copy`, `copy_status`, `resolve_agent_approval` dan `send_channel_message` yang dapat ditunda. Kelimanya tidak dipanggil dalam sampel kalibrasi. Tool lain termasuk `read_attachment`, kontrol workflow, penggunaan skill dan komunikasi antar-agent tetap langsung terlihat saat tersedia. Definisi dengan nama skill atau plugin yang dikenali dilindungi dari seleksi.
- Tool wajib, penyebutan eksplisit pada instruksi atau permintaan, jejak pemanggilan, referensi portal dan ID approval dapat membuka schema lebih awal. Portal dan pemeriksaan status dibuka berpasangan. Setelah `list_sessions`, schema pengiriman kanal yang tersedia ikut dibuka. Klaim keliru bahwa tool hilang dapat memicu koreksi terbatas pada jalur yang sudah ada.
- Katalog inti dan `load_tool_schemas` tetap di depan. Skill dan schema yang dibuka ditambahkan di belakang. Loader menampilkan nama dan kegunaan, dengan daftar nama dalam enum yang bertahan saat deskripsi dipadatkan. Sekali panggil membuka seluruh kelompok yang tersedia untuk sisa turn. Loader tidak mengeksekusi tindakan, mengubah assignment, atau memuat definisi dari sesi lain. Panggilan tindakan tetap mengikuti guard, otorisasi dan approval yang berlaku. Loader tetap dalam daftar setelah dipakai demi kestabilan urutan.
- Jika Agent State melarang loader, gunakan jalur biasa. Saat tersisa dua iterasi, semua schema kandidat dibuka otomatis. Batas iterasi, fallback, batas konteks dan kebijakan keamanan tetap berlaku. Jalur lama bisa melakukan pruning setelah tiga iterasi. Pada turn dengan seleksi aktif, pruning berdasarkan jumlah iterasi diganti dengan daftar inti yang stabil.
- Untuk kembali ke pruning lama, atur `SELECTIVE_TOOL_EXPOSURE=0` dan mulai ulang proses. Lihat [.env.example](../.env.example) dan [config.py](../config.py). Perubahan tidak mengedit konfigurasi lokal atau melakukan deploy.

## Perbandingan sebelum dan sesudah

[Benchmark](../scripts/benchmark_tool_exposure.py) memutar ulang array tools dari arsip lokal. Baseline menggunakan array asli. Kandidat menghitung tampilan tanpa melihat respons yang akan datang. Hanya setelah mengukur tampilan, panggilan dalam respons saat itu dipakai untuk mempersiapkan request berikutnya. Pengujian pemulihan memakai salinan kebijakan terpisah.

| Metrik | Sebelum | Sesudah |
|---|---:|---:|
| Request | 14.025 | 14.025 |
| Estimasi token schema | 80.105.815 | 72.572.273 |
| Jumlah definisi terkirim, termasuk loader | 480.475 | 432.679 |
| Request dengan daftar berbeda dari arsip | 0 | 12.048 |
| Tool call dengan schema langsung | 10.793 / 10.798 | 10.793 / 10.798 |
| Panggilan tanpa schema pada baseline | 5 | 5 |
| Perubahan schema dalam turn | 82 / 10.098 | 82 / 10.098 |
| Perubahan dalam turn selain penambahan di akhir | 31 | 31 |
| Perubahan schema antar-turn berurutan | 28 / 3.514 | 28 / 3.514 |
| Kegagalan pemulihan definisi asli | — | 0 / 12.484 |

Hitungan memakai `cl100k_base` atas `json.dumps(tools)`, dengan nol untuk daftar kosong. Hanya request dengan pesan, model teridentifikasi selain `fallback-model`, durasi positif dan prompt token positif yang masuk. Perbandingan memakai baris bersebelahan dalam file, agent, sesi dan model yang sama. Perubahan diukur pada seluruh serialisasi daftar. Untuk ukuran penambahan di akhir, penutup array lama dikecualikan.

Pada eksperimen awal, perubahan lintas turn mencapai 75. Sebanyak 46 berasal dari replay yang belum memulihkan posisi skill. Runtime memiliki daftar skill sesi. Replay memperkirakannya dari fungsi baru setelah `use_skill` yang masih ada di request berikutnya. Satu perubahan lainnya berasal dari aktivasi pembaca lampiran. Mempertahankan `read_attachment` di inti mengurangi potensi penghematan tetapi menjaga akses langsung dan mengembalikan jumlah perubahan ke 28.

Arsip berisi katalog setelah pruning dan tidak merekam seluruh konfigurasi runtime, guard, assignment atau batas iterasi. Replay tidak merekonstruksi tool yang sudah dihapus sebelum pencatatan. Korpus yang sama dipakai untuk memilih kandidat dan mengukur dampak. Hasil ini adalah proyeksi retrospektif dengan urutan panggilan tetap. Lima panggilan tanpa schema sejak awal tetap dihitung terpisah.

## Biaya penemuan tool

Simulasi deterministik memakai 19 definisi di repositori, tiga panggilan umum, satu tindakan target, lalu jawaban akhir. Jika target belum terlihat, simulasi menambahkan satu putaran discovery. Kolom token hanya mencakup schema.

| Skenario | Request awal → P1 | Token awal → P1 |
|---|---:|---:|
| Baca file | 5 → 5 | 15.345 → 13.895 |
| Baca lampiran | 5 → 5 | 15.345 → 13.895 |
| Path portal eksplisit | 5 → 5 | 15.345 → 15.345 |
| Cek job tanpa nama tool atau path portal | 5 → 6 | 15.345 → 17.474 |

Kasus terakhir memerlukan tambahan 2.129 token schema, ditambah pesan, hasil loader dan output yang tidak dihitung di sini. Pada katalog portal kecil, petunjuk eksplisit menyisakan hanya satu kandidat sehingga konfigurasi awal tetap dipakai. Discovery dapat menghabiskan satu iterasi, memicu pemadatan, atau menambah latency. Perubahan urutan pada peluncuran pertama bisa menyebabkan cache lama tidak cocok.

## Validasi dan reproduksi

Jalankan dari root proyek. Replay membutuhkan arsip lokal di `agents/*/llm_traces/*.jsonl` atau direktori alternatif melalui `--root`. Angka berubah jika arsip bertambah. Mode sintetis tidak membutuhkan arsip.

```sh
.venv/bin/python scripts/benchmark_tool_exposure.py
.venv/bin/python scripts/benchmark_tool_exposure.py --candidate
.venv/bin/python scripts/benchmark_tool_exposure.py --synthetic
.venv/bin/python scripts/benchmark_tool_exposure.py --synthetic --candidate
.venv/bin/python -m pytest -q unit_tests/test_tool_exposure.py unit_tests/test_skill_session_persistence.py
```

Sebanyak 390 tes terpilih lulus dalam beberapa kelompok, termasuk tes server tiruan lokal dan tiga tes mock JavaScript dengan Node dari Homebrew. [Tes kebijakan](../unit_tests/test_tool_exposure.py) mencakup urutan deterministik, schema wajib, pembatasan katalog, pemadatan, pembaruan dan pencabutan definisi. [Tes loop](../unit_tests/test_skill_session_persistence.py) memeriksa kelima fungsi dengan executor tiruan dan argumen asli, isolasi sesi, guard yang menolak, batas iterasi, pemulihan skill, koreksi klaim dan sakelar fitur. Respons model ditentukan oleh tes. Tidak ada pesan kanal, persetujuan atau penghapusan nyata dalam simulasi.

Peninjauan persetujuan otomatis menolak pengiriman definisi tool lokal ke DeepSeek karena izin ekspor data internal belum diberikan. Benchmark P1 berjalan lokal. Tidak ada angka live untuk kualitas pemilihan tool, reasoning, keberhasilan tugas, cached input, biaya, komputasi prefill, memori KV, TTFT atau latency. DeepSeek memerlukan kecocokan dengan unit prefix yang sudah disimpan. Kesamaan daftar tool saja tidak menjamin cache hit. [Dokumentasi resmi DeepSeek](https://api-docs.deepseek.com/guides/kv_cache/)

Untuk evaluasi produksi, bandingkan kelompok sesi dengan dan tanpa fitur pada provider, model, distribusi tugas dan budget yang setara. Pantau event `active_context_projection` melalui `selective_tool_exposure`, `deferred_tool_count`, `initial_tool_tokens` dan `effective_tool_tokens`. Pisahkan turn dengan loader, hit dan miss provider, jumlah round trip, biaya per tugas sukses, akurasi argumen dan rasio penyelesaian untuk setiap kelompok tool. Prioritaskan kasus langka tanpa petunjuk eksplisit. Matikan fitur jika kualitas atau isolasi turun.
