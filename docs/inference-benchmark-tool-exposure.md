# Evonic P1 — selective tool exposure

Bandingkan ukuran schema, kestabilan urutan dan kemampuan memulihkan setiap tool yang diizinkan. Skenario sintetis di bawah menunjukkan biaya tambahan jika agent perlu menemukan tool.

## Perubahan runtime

[Loop agent](../backend/agent_runtime/llm_loop.py) memilih tampilan setelah katalog, skill sesi, dan instruksi awal tersedia, sebelum proyeksi konteks dan perhitungan budget. [ToolExposure](../backend/tool_exposure.py) hanya menyimpan nama, urutan dan katalog penemuan selama satu turn. Definisi fungsi dibaca dari daftar terkini. Tidak ada penyimpanan prompt atau KV baru. Katalog terurut berdasarkan nama fungsi, sedangkan urutan properti, deskripsi, enum dan constraint pada setiap schema asli tetap utuh.

- Berlaku secara default untuk agent utama dengan built-in aktif, minimal 4 iterasi, minimal 16 tool dan setidaknya 3 kandidat yang bisa ditunda. Jika hanya tersisa satu atau nol setelah pemeriksaan kebutuhan awal, gunakan jalur lama. Ambang ini adalah pilihan desain konservatif. Explorer, sub-agent, nama ganda, benturan nama loader dan katalog kecil memakai jalur lama.
- Hanya `cleanup_attachments`, `portal_copy`, `copy_status`, `resolve_agent_approval` dan `send_channel_message` yang dapat ditunda. Tool lain termasuk `read_attachment`, kontrol workflow, penggunaan skill dan komunikasi antar-agent tetap langsung terlihat saat tersedia. Definisi dengan nama skill atau plugin yang dikenali dilindungi dari seleksi.
- Tool wajib, penyebutan eksplisit pada instruksi atau permintaan, jejak pemanggilan, referensi portal dan ID approval dapat membuka schema lebih awal. Portal dan pemeriksaan status dibuka berpasangan. Setelah `list_sessions`, schema pengiriman kanal yang tersedia ikut dibuka. Klaim keliru bahwa tool hilang dapat memicu koreksi terbatas pada jalur yang sudah ada.
- Katalog inti dan `load_tool_schemas` tetap di depan. Skill dan schema yang dibuka ditambahkan di belakang. Loader menampilkan nama dan kegunaan, dengan daftar nama dalam enum yang bertahan saat deskripsi dipadatkan. Sekali panggil membuka seluruh kelompok yang tersedia untuk sisa turn. Loader tidak mengeksekusi tindakan, mengubah assignment, atau memuat definisi dari sesi lain. Panggilan tindakan tetap mengikuti guard, otorisasi dan approval yang berlaku. Loader tetap dalam daftar setelah dipakai demi kestabilan urutan.
- Jika Agent State melarang loader, gunakan jalur biasa. Saat tersisa dua iterasi, semua schema kandidat dibuka otomatis. Batas iterasi, fallback, batas konteks dan kebijakan keamanan tetap berlaku. Jalur lama bisa melakukan pruning setelah tiga iterasi. Pada turn dengan seleksi aktif, pruning berdasarkan jumlah iterasi diganti dengan daftar inti yang stabil.
- Untuk kembali ke pruning lama, atur `SELECTIVE_TOOL_EXPOSURE=0` dan mulai ulang proses. Lihat [.env.example](../.env.example) dan [config.py](../config.py). Perubahan tidak mengedit konfigurasi lokal atau melakukan deploy.

## Metode replay

[Benchmark](../scripts/benchmark_tool_exposure.py) memutar ulang array tools. Baseline menggunakan array asli. Kandidat menghitung tampilan sebelum melihat respons. Panggilan dari respons tersebut hanya memengaruhi request berikutnya. Uji pemulihan seluruh definisi memakai salinan kebijakan terpisah.

Hitung `cl100k_base` atas `json.dumps(tools)` dan gunakan nol untuk daftar kosong. Pilih request dengan pesan, model teridentifikasi selain `fallback-model`, durasi positif dan prompt token positif. Bandingkan baris bersebelahan dalam file, agent, sesi dan model yang sama. Bandingkan seluruh serialisasi daftar untuk mendeteksi perubahan. Abaikan penutup array lama ketika menguji apakah perubahan hanya menambahkan schema di akhir.

Ukur akses langsung sebelum dan sesudah. Pisahkan panggilan tanpa schema pada baseline dari kehilangan akses baru. Periksa perubahan dalam satu turn maupun antar-turn. Jika posisi skill sesi tidak tercatat, perkirakan dari fungsi baru setelah `use_skill` yang masih ada pada request berikutnya.

Arsip dapat berisi katalog setelah pruning tanpa konfigurasi runtime, guard, assignment atau batas iterasi lengkap. Replay tidak merekonstruksi tool yang sudah dihapus sebelum pencatatan. Urutan panggilan tetap sehingga hasil replay tidak mengukur kemampuan model memilih tindakan baru.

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

[Tes kebijakan](../unit_tests/test_tool_exposure.py) mencakup urutan deterministik, schema wajib, pembatasan katalog, pemadatan, pembaruan dan pencabutan definisi. [Tes loop](../unit_tests/test_skill_session_persistence.py) memeriksa kelima fungsi dengan executor tiruan, argumen asli, isolasi sesi, guard yang menolak, batas iterasi, pemulihan skill, koreksi klaim dan sakelar fitur.

Simulasi schema tidak mengukur kualitas model, cached input, biaya, komputasi prefill, memori KV, TTFT atau latency secara langsung. DeepSeek memerlukan kecocokan dengan unit prefix yang telah disimpan. [Dokumentasi resmi DeepSeek](https://api-docs.deepseek.com/guides/kv_cache/)

Untuk evaluasi produksi, bandingkan kelompok sesi dengan dan tanpa fitur pada provider, model, distribusi tugas dan budget yang setara. Pantau event `active_context_projection` melalui `selective_tool_exposure`, `deferred_tool_count`, `initial_tool_tokens` dan `effective_tool_tokens`. Pisahkan turn dengan loader, hit dan miss provider, jumlah round trip, biaya per tugas sukses, akurasi argumen dan rasio penyelesaian untuk setiap kelompok tool. Prioritaskan kasus langka tanpa petunjuk eksplisit. Matikan fitur jika kualitas atau isolasi turun.
