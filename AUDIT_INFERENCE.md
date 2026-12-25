# Audit inference Evonic

Basis kode `7fe29f78`. Audit lokal 24 Desember 2026. Angka historis mencakup berbagai versi aplikasi dan workload pengujian. Semua angka setelah perubahan berasal dari pengujian lokal tanpa memanggil model eksternal.

## 1. Executive Summary

**Prioritas utama adalah penggunaan ulang konteks pada awal turn.** Dari 81.351.865 token input tanpa cache di trace terpilih, 61.729.149 berada pada request pertama segmen. Sebaliknya, 9.417 transisi yang hanya menambahkan pesan dengan model dan tool tetap semuanya melaporkan sebagian input terbaca dari cache. Mengubah riwayat pada tiap iterasi berpotensi mengorbankan keuntungan ini.

Patch memindahkan jam otomatis, mempertahankan instruksi skill aktif, menghilangkan pembangunan tool ganda, memadatkan JSON dan memperbaiki telemetri cache. Replay hasil tool turun 408.731 token ekuivalen cl100k. Penghematan bersih seluruh sistem, tagihan, TTFT, memori dan kualitas agen masih perlu A/B dengan model. Belum ada perubahan model, izin tool, batas reasoning, kebijakan retensi maupun konfigurasi server.

## 2. Current Architecture Analysis

1. `backend/agent_runtime/runtime.py` menerima pesan, menangani perintah lokal, antrean dan interupsi, memilih sesi serta jalur CMP. Epoch menghalangi pemakaian riwayat yang telah dihapus.
2. `prefetch.py` atau `context.py` membangun prompt, tool sesuai kanal/sesi dan riwayat. Sumber meliputi SYSTEM.md, KB, EvoMem, skill, variabel, instruksi workspace, identitas, ringkasan serta ekor JSONL atau SQLite. Cache string per agen dan prefetch Python menghemat pekerjaan lokal. Keduanya tidak menyimpan KV model.
3. `llm_loop.py::run_tool_loop` memulihkan skill sesi, merender state, memeriksa injeksi, memperbaiki pasangan tool, memilih schema, lalu menjalankan `active_context.py`. Default kode memakai enforced, dua kelompok terbaru, ambang berbasis kapasitas 85% atau fallback 12.000 token. Konfigurasi runtime bisa berbeda.
4. `request_budget.py::plan_request` mengkalibrasi estimasi terhadap prompt provider, mencadangkan output dan membatasi konteks. `EffectiveRequest` membedakan payload awal, retry dan fallback. `llm_client.py` menormalisasi pesan, termasuk menggabungkan system di depan untuk template ketat. Sebagian adapter memakai jalur CLI/Responses sendiri.
5. Tool dijalankan sesuai guard, approval dan kemampuan paralel. Setelah redaksi, DB/chatlog menyimpan hasil penuh. Jalur model melewati RTK, penyaringan base64 dan batas panjang. Loop berakhir melalui respons, gate, stop, penanganan error atau batas iterasi. Ringkasan, pemrosesan pengetahuan dan prefetch bisa menambah pekerjaan setelah jawaban.
6. `llm_usage_events.py` mengirim event ke Token Monitor. Jika arsip aktif, loop merekam request berhasil. Retry gagal, fallback internal, biaya eksternal dan seluruh proses background tidak selalu tampak di trace utama.

## 3. Token Consumption Breakdown

**Sampel A, trace.** Dari 27.788 baris pada 428 file, dipakai 14.025 dengan model, messages, prompt positif dari `response.usage`, durasi positif dan tanpa fixture `fallback-model`. Semuanya memiliki angka cache valid. Segmen adalah rangkaian berurutan dalam satu file untuk agent, session dan turn_index sama. Baris terlewat memutus rangkaian. Ada 3.927 segmen. Segmen tidak membuktikan tugas berhasil.

| Model pada trace | Request | Input | Output | Hit request | Hit token |
|---|---:|---:|---:|---:|---:|
| Gemma4-12B | 10.622 | 220.781.758 | 2.649.773 | 64,16% | 69,06% |
| Qwen3.5-9B | 1.275 | 46.868.376 | 214.177 | 79,61% | 91,25% |
| deepseek-v4-flash | 1.095 | 37.464.628 | 614.875 | 99,18% | 85,74% |
| deepseek-v4-pro | 218 | 9.087.432 | 130.073 | 95,87% | 86,96% |
| evonic/evomodel-v1.7-Q8 | 596 | 9.564.199 | 146.810 | 93,12% | 90,07% |
| Semua, termasuk model lain | 14.025 | 327.664.357 | 3.898.890 | 69,87% | 75,17% |

Cache read 246.312.492 token, 9.799 request. Durasi per call p50/p95 2.357/10.869 ms. Prompt p50/p95 16.441/67.971. Median awal 14.583, median iterasi lanjutan 17.193,5. Delta terhadap call sebelumnya p50/p95 +444/+3.260. Delta setiap call lanjutan terhadap awal segmen +3.632/+63.100. Sampel panjang berkontribusi lebih banyak observasi.

**Komponen estimasi lokal.** Penghitungan cl100k_base per bagian teks yang dikirim ulang, termasuk pengulangan antarpanggilan. Tokenisasi JSON schema dan call memakai json.dumps. Tidak termasuk semua pembungkus template, gambar atau chunk nonteks. Angka ini tidak bisa direkonsiliasi langsung ke tagihan.

| Bagian | Token lokal |
|---|---:|
| Hasil tool | 92.702.691 |
| Schema tool | 80.105.815 |
| System gabungan | 65.597.277 |
| reasoning_content dalam riwayat | 30.439.450 |
| Tool calls | 22.015.902 |
| User | 21.771.233 |
| Assistant teks | 9.964.628 |

**Sampel B, Token Monitor.** Database lokal dibaca read-only. Dari 32.388 baris periode 27 Juni–6 Desember 2026 UTC, 28.837 memenuhi `estimated=0 AND duration_ms>0`, total 532.446.146 input dan 12.697.122 output. Jangan menjumlahkannya dengan A karena tumpang tindih. Provider kosong pada 25.959 baris terpilih. Nama model tidak menentukan mesin atau tarif.

| Source | Call | Input | Output |
|---|---:|---:|---:|
| agent_turn | 18.396 | 466.967.715 | 5.393.858 |
| kb_organizer | 1.067 | 28.372.220 | 580.329 |
| explorer | 1.077 | 14.966.169 | 185.830 |
| cmp | 1.708 | 7.405.568 | 819.528 |
| summarizer | 1.421 | 7.231.092 | 3.879.311 |
| memory | 455 | 815.803 | 368.956 |
| other | 4.369 | 6.416.463 | 1.055.508 |

Summarizer menonjol pada output. Di sampel A, explorer dan organizer masing-masing memakai 5.463.953 dan 4.192.308 input. Overhead delegasi bersih belum diketahui karena tidak ada pembanding tugas sama tanpa delegasi. Skill, KB, plan dan identitas sering sudah tergabung menjadi satu system. Diperlukan penghitung sebelum penggabungan untuk memisahkannya secara andal.

## 4. KV Cache & Prompt Caching Audit

| Sasaran | Ukuran benar | Interpretasi |
|---|---|---|
| Token | Input dan output logis | Cache hit tetap memakai jendela konteks. |
| Biaya | Baca, tulis, input biasa, output per SKU | Diskon dan harga tulis bergantung kontrak. |
| Prefill | prompt_n, prompt_ms atau metrik engine | Read bisa mengurangi komputasi prefix. 12.472 trace bertiming mencatat 73.329.018 prompt_n dan 16.409.018 ms prompt_ms dibulatkan. |
| Memori KV | Blok aktif, kapasitas, eviction, byte per perangkat | Reuse bisa memperpanjang residensi. Token API tidak mengukur VRAM. |
| Latency | TTFT, decode, antrean dan end-to-end | Prefill hanya satu bagian dari latensi. |

**Provider dan engine.** Token Monitor mencatat llama.cpp serta provider custom dengan model DeepSeek. Jalur lain di bawah adalah kemampuan kode atau opsi infrastruktur. Dukungan aktual harus ditentukan per endpoint dan versi.

- DeepSeek mendokumentasikan reuse otomatis berdasarkan prefix, batas request, prefix bersama dan interval. Pembuatan dapat memerlukan beberapa detik, pembersihan umumnya dalam hitungan jam hingga hari. Bandingkan hit/miss native dengan field kompatibel tanpa menjumlahkan keduanya. Gateway custom bisa berbeda. [DeepSeek Context Caching](https://api-docs.deepseek.com/guides/kv_cache/)
- llama.cpp menyediakan pengaturan cache prompt, slot, reuse melalui KV shifting dan tipe K/V. Cek versi binary, flag, konkurensi dan kebijakan slot sebelum tuning. Nama file bobot Q4 atau Q8 tidak menetapkan tipe KV. [llama.cpp server](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)
- OpenAI membutuhkan prefix hasil rendering yang cocok, termasuk tool dan pengaturan relevan. Batas lookup, retensi, breakpoint dan harga bergantung model. Jangan meneruskan opsi API publik secara otomatis ke Codex OAuth/CLI, OpenCode atau gateway kompatibel. [OpenAI Prompt Caching](https://developers.openai.com/api/docs/guides/prompt-caching)
- Anthropic mendukung cache_control, default lima menit dan opsi satu jam berbiaya berbeda. Urutan reuse mencakup tools, system lalu messages. Adapter HTTP Evonic belum mengirim breakpoint. Untuk trafik berulang uji breakpoint setelah blok stabil hanya jika endpoint mendukung dan panjang minimum model terpenuhi. [Claude Prompt Caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- Ollama native di Evonic memetakan prompt_eval_count dan eval_count. Jangan menurunkan jumlah hit dari durasi. Bedakan opsi KV per backend dan cache percakapan MLX. [Ollama FAQ](https://docs.ollama.com/faq)
- vLLM merupakan opsi bila server dikendalikan sendiri. Uji APC untuk prefill, paged KV untuk alokasi blok dan fragmentasi, FP8 bila perangkat dan kalibrasi mendukung, serta offload bila transfer lebih murah daripada recompute. Periksa eviction, antrean, bandwidth dan kualitas. [APC](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching/) · [Isolasi blok](https://docs.vllm.ai/en/latest/design/prefix_caching/) · [KV FP8](https://docs.vllm.ai/en/latest/features/quantization/quantized_kvcache/) · [Offloading](https://docs.vllm.ai/en/latest/configuration/engine_args/)

Tidak ada akses yang diasumsikan ke KV internal API managed. Evonic tidak menambahkan penyimpanan KV, hasil tool atau riwayat bersama lintas sesi.

## 5. Root Cause Analysis

| Kategori transisi di A | Request | Hit request | Hit token | Input tanpa read |
|---|---:|---:|---:|---:|
| Awal segmen | 3.927 | 6,01% | 1,26% | 61.729.149 |
| Hanya append | 9.417 | 100% | 96,96% | 7.632.172 |
| Perubahan awal pada system berpenanda Agent State | 551 | 14,34% | 4,57% | 10.319.131 |
| Schema atau urutan tool berubah | 82 | 23,17% | 12,93% | 1.576.673 |
| Perbedaan awal pada pesan user | 48 | 100% | 93,47% | 94.740 |

Antarsegmen bersebelahan dengan sesi, agen dan model sama, 3.492 pasangan memiliki tool sama tetapi pesan pertama berubah. Pada 1.727 pasangan, menghapus blok jam membuat teks pertama identik. Hanya 26 dari 1.727 request itu melaporkan hit, dengan 33.245.407 token tanpa read. Ini subset awal segmen. Pesan berikutnya, jeda, routing, slot dan eviction tetap bisa berbeda. Penanda Agent State juga bisa berada dalam system gabungan yang berubah karena bagian lain. Korelasi ini berguna untuk memilih eksperimen, bukan proyeksi penghematan.

## 6. Identified Inefficiencies

- Jam per detik mendahului petunjuk workspace, perintah dan artefak. Placeholder inline dan variabel sesi juga dapat mengubah awal prompt. State, ledger, CMP dan summary yang diperbarui bisa memotong reuse karena system dikonsolidasikan di depan.
- Pada jalur tanpa prefetch, build_tools dipanggil kembali tanpa session_id. Perhitungan kedua berpotensi mengabaikan suppressor sesi. Pruning mulai iterasi ketiga dapat mengubah schema. Schema stabil bernilai tinggi walaupun panjang.
- Receipt skill menggantikan pesan yang dirujuk. Pada sesi yang dipulihkan model dapat kehilangan satu-satunya instruksi. use_skill juga dapat mengulangi system_md di hasil tool. Jangan hapus salinan terakhir saat kompaksi.
- Ada 1.652 pengulangan objek function persis dari 10.798 call dalam segmen setelah pengurutan key. Ini termasuk polling, verifikasi dan kemungkinan mutasi. Tidak semua dapat dihilangkan. Repetisi reasoning semantik belum terukur.
- Estimator lokal tidak sepenuhnya menghitung reasoning_content, gambar dan chat template. Estimasi event yang kehilangan usage sebelumnya juga melewatkan schema dan argumen. Token Monitor lama menghitung biaya dari input/output biasa dan menyebut selisih prompt-read sebagai billable_input_tokens. Read dapat tetap ditagih.

## 7. Prioritized Optimization Matrix

Dampak adalah prioritas rekayasa berdasarkan paparan yang terukur. Angka paparan tidak seluruhnya bisa dihemat. Kompleksitas dan risiko relatif terhadap harness sekarang.

| ID | Intervensi | Dampak utama | Kompleksitas | Risiko | Status |
|---|---|---|---|---|---|
| A | Pisahkan jam dari instruksi stabil | Prefix, tinggi untuk diuji | Rendah | Rendah | Diterapkan |
| B | Ukur coverage dan hit yang benar | Akurasi biaya dan budget, tinggi | Rendah | Rendah | Diterapkan |
| C | Satu daftar tool per sesi dan turn | CPU dan isolasi | Rendah | Rendah | Diterapkan pada jalur utama |
| D | JSON tool ringkas konsisten | Token, kecil | Rendah | Rendah | Diterapkan |
| E | Pertahankan instruksi skill aktif | Kualitas dan prefix | Rendah | Sedang | Diterapkan |
| F | Ukur slot dan routing awal turn | Prefill, berpotensi tinggi | Sedang | Sedang | Eksperimen pertama |
| G | Stabilkan state, schema dan kompaksi | Prefill dan input | Sedang | Sedang | Shadow |
| H | Batasi hasil besar dan baca ulang yang aman | Input dan iterasi | Sedang | Sedang | Pilot |
| I | Ringkasan inkremental dan retrieval | Output dan memori jangka panjang | Sedang | Sedang | Pilot |
| J | Anggaran per tugas, retry dan delegasi | Call dan output | Sedang | Sedang | Pilot |
| K | Kebijakan cache khusus endpoint | Biaya dan TTFT | Sedang | Sedang | Bersyarat |
| L | Alokasi dan presisi KV | Kapasitas, belum terukur | Tinggi | Tinggi | Hanya jika ada tekanan memori |

## 8. Proposed Architecture

Susun satu snapshot izin per turn, lalu pisahkan blok menurut laju perubahannya. Urutan berikut adalah urutan logis. Urutan final mengikuti template provider.

- **Statis** mencakup kebijakan keselamatan, persona dan schema inti versi tertentu. Gunakan urutan registri deterministik. Jangan mengurutkan ulang properti yang berarti bagi model atau mengubah tanda tangan tool.
- **Semi-statis** mencakup workspace, kemampuan yang diizinkan, skill aktif, instruksi kanal, KB relevan dan identitas dalam batas sesi. Versikan per perubahan hak akses, model, manifest, KB dan epoch. Jangan menyimpan interpolasi variabel sesi ke cache per agen.
- **Dinamis** mencakup waktu, status tugas, ringkasan, hasil retrieval dan pesan terbaru. Pertahankan role dan prioritas instruksi. Letakkan yang berubah paling akhir di dalam role yang diperbolehkan. Untuk template system tunggal, pertahankan state penting di system. Tambahkan pasangan assistant/tool lengkap.
- **Observasi** mencatat ukuran per blok, jenis perubahan pertama dan versi konfigurasi tanpa isi, ID pengguna asli atau kredensial. Bandingkan fingerprint ber-HMAC hanya dalam lingkup sesi. Rotasi saat clear, pergantian workspace, pengguna atau izin. Fingerprint bentuk di request_budget tidak cukup untuk menyatakan isi identik.

## 9. Code-Level Recommendations

### A — Jam otomatis

`backend/agent_runtime/context.py::build_system_prompt` kini memakai `return prompt + clock_suffix`. Jam tetap akurat pada saat build dan placeholder eksplisit dipertahankan. Ini memperpanjang prefix sebelum perbedaan pertama tanpa menargetkan pengurangan panjang. Risiko urutan dan waktu prefetch lama diuji dengan jam terkendali serta jeda antar-turn. Ukur read dan prompt_ms di endpoint untuk menilai biaya. Jam masih mendahului blok lain yang digabungkan kemudian oleh client.

### B — Accounting

`backend/llm_usage_events.py`, `llm_client.py`, `backend/provider/{claude_cli,agy_cli,codex_client}.py` dan `plugins/token_monitor/{handler,db}.py` memisahkan data hilang dari nol. `anthropic_prompt_usage` menghitung input biasa + read + creation. DeepSeek memakai field native hanya jika detail kompatibel tidak tersedia. Fallback estimasi memasukkan schema dan argumen. Snapshot menampilkan prompt penuh, dua hit rate dan cakupan. Migrasi menambahkan dua kolom nullable tanpa merekayasa data historis. Tidak ada penghematan inference langsung. Risiko budget berubah ketika angka Anthropic dikoreksi. Verifikasi respons mock, migrasi, dashboard, threshold kompaksi dan rekonsiliasi tagihan. Field lama billable_input_tokens dipertahankan untuk kompatibilitas. Jangan pakai sebagai biaya.

### C — Snapshot tool

`runtime.py::_do_process_inner` memakai kembali hasil `build_tools(agent, channel_id=ctx.channel_id, session_id=ctx.session_id)`. Sebelumnya hasil pertama ditimpa. Dua build menjadi satu pada jalur tanpa prefetch. Tidak berarti schema sebelumnya dikirim dua kali. Manfaat langsung adalah CPU lokal dan konsistensi. Tetap jalankan guard saat eksekusi. Uji ask_user antar dua sesi, prefetch, explorer dan perubahan izin sebelum eksekusi.

### D — Format hasil

`backend/tool_payload.py` dan `llm_loop.py` menerapkan `json.dumps(value, separators=(",", ":"))` hanya jika serialisasi default sama persis dengan input. Berlaku pada history saat masuk loop dan hasil normal setelah filter serta truncation. Data penuh dan pairing dipertahankan. Lewati data nonkanonik, key ganda, angka yang berubah dan input di atas 65.536 karakter. Pergantian format sekali bisa membuat cache dingin. Ukur CPU parse dan hit lintas turn. Uji kesetaraan nilai, escape, kode, unicode, error dan data terpotong. Dampak lokal ada di bagian 11.

### E — Skill

`llm_loop.py` mempertahankan satu blok system per ID aktif sampai unload. Rumusnya `block = marker + system_md`. Mengganti blok dengan receipt membuat prefix berubah dan instruksi hilang. Uji restore, dua iterasi, unload dan clear. Token mentah dapat bertambah sebesar selisih panjang instruksi dan receipt pada tiap iterasi. Hanya hilangkan salinan system_md dari hasil use_skill dalam eksperimen terpisah jika blok lengkap tetap ada pada request final. Periksa keberhasilan tugas skill panjang dan overflow.

### F — Routing awal turn

Di `llm_client.py` dan server llama.cpp, kelompokkan `(model, template_version, session_epoch, worker, idle_bucket)` lalu bandingkan request sesi sama pada worker sama dan berbeda. Lihat log slot tanpa prompt. Periksa cache_prompt, ukuran slot, eviction dan konkurensi. 61.729.149 token awal tanpa read adalah paparan. Manfaat biaya bergantung tarif atau pengurangan waktu compute lokal. Jangan mengunci slot lintas pengguna atau meneruskan ID mentah ke endpoint asing. Uji satu klien lalu konkurensi produksi dan p95 antrean. Batalkan affinity bila pemerataan beban memburuk.

### G — State, schema dan kompaksi

Di `agent_state.py::render`, `active_context.py`, `request_budget.py` dan `llm_loop.py::_prune_tools`, simulasikan `keep = fits_with_reserve and cost_keep <= cost_rewrite`. Jangan pernah menahan pembaruan izin atau status tugas. Stabilkan bagian plan yang identik, gunakan lazy load sesuai manifest dan pertahankan schema selama fase tugas bila muat. Hindari mengganti ledger terus-menerus dengan dua ambang terpisah untuk masuk dan keluar kompaksi. Snapshot hanya diperbarui saat batas, perubahan kemampuan atau fase. Perubahan system berpenanda state dan perubahan tool mencakup sekitar 11,90 juta input tanpa read. Verifikasi rasio read, ukuran ledger, JSON valid, alat terlambat tersedia, overflow, task recall dan loop panjang. Jangan mengurangi reasoning_content yang disyaratkan provider.

### H — Tool besar dan pengulangan

Di `backend/tools/`, `llm_tool_executor.py` dan `llm_loop.py`, gunakan `read(path, offset, limit, revision)` dengan jumlah total, cursor dan referensi hasil yang hanya bisa dibuka pemilik sesi setelah pemeriksaan akses. Prioritaskan filter sebelum serialisasi. Memoisasi per turn hanya untuk read deterministik dengan versi sumber identik. Batalkan saat mutasi, perubahan izin atau epoch. Gabungkan pembacaan independen melalui executor paralel yang ada. Jangan memoize polling, secret, eksekusi shell, mutasi atau pemeriksaan sesudah perubahan. Hasil lebih kecil mengurangi input berulang tetapi pagination dapat menambah call. Bandingkan total call, byte, TTFT, jawaban pada informasi halaman akhir dan isolasi referensi. Ukur bagian aman dari 1.652 pengulangan terlebih dahulu.

### I — Memori dan ringkasan

Di `summarizer.py`, `summary_compactor.py`, `evomem_client.py` dan `cmp/compactor.py`, terapkan pemeriksaan `if last_summarized_id == eligible_tail_id: skip` sebelum antrean dan setelah lock bila belum dicakup watermark jalur terkait. Uji ringkasan delta untuk pesan baru dengan ledger keputusan, batasan, entitas dan bukti. Ambil detail KB melalui retrieval berizin, stabilkan urutan skor seri dan simpan referensi sumber. Jangan memasukkan pesan no_memory. Paparan summarizer 3.879.311 output. Delta dapat mengurangi decode, tetapi ringkasan baru mengubah prefix. Uji LongMemEval, CMP, recall entitas, bukti, URL, instruksi bertentangan dan pemulihan setelah clear.

### J — Orkestrasi

`llm_client.py::chat_completion` dan loop punya jalur fallback. Catat `attempt_key=(target, payload_digest, error_class, epoch)` dalam satu tugas dan telusuri duplikasi sebelum membatasi retry. Error bentuk memerlukan perubahan request. Pertahankan retry transient terbatas dan penghentian stop. Gunakan guard loop yang ada serta verifikasi deterministik untuk schema, status file dan hasil tes. Jika bukti selesai dan gate terpenuhi, hindari nudge tambahan. Di `task_classifier.py`, `subagent_manager.py` dan `explorer.py`, pilih budget dari risiko, sisa konteks dan kebutuhan verifikasi. Delegasikan hanya pekerjaan independen dengan brief, cakupan izin, referensi dan kriteria selesai. Kembalikan bukti ringkas. Hindari pergantian model di tengah prefix hangat kecuali perlu eskalasi. Uji biaya gabungan induk-anak, duplikasi, kegagalan transient, stop dini dan tugas kompleks. Satu call yang benar-benar dihindari menghemat input berbobot cache dan output call itu.

### K — Konfigurasi provider

`llm_client.py` dan adapter provider perlu capability eksplisit per endpoint. Contoh eksperimen Anthropic adalah `stable_block["cache_control"] = {"type": "ephemeral"}` pada blok kompatibel setelah pemisahan instruksi. Untuk OpenAI gunakan opsi routing/retensi hanya bila model mendukung. Jangan menambahkan field asing ke gateway. Bandingkan biaya tulis dan baca dengan kontrol tanpa breakpoint, termasuk cold start dan jeda panjang. Risiko biaya tulis berlebih dan retensi ditangani dengan opt-in serta batas isolasi. Jangan melakukan warm-up berbayar tanpa manfaat terukur.

### L — Memori KV

Pada server yang dikelola sendiri ukur `active_blocks * bytes_per_block` dan byte teralokasi terpisah. Untuk attention standar, estimasi kasar KV per token adalah `2 × layers × kv_heads × head_dim × bytes_per_element` sebelum overhead. Jangan gunakan langsung untuk MLA, hybrid atau sliding window. Bandingkan baseline, paged allocation/APC, tipe KV yang didukung, lalu offload satu per satu. Gunakan salt terisolasi per batas kepercayaan bila didukung. Potensi berupa kapasitas atau throughput, tanpa pengurangan token logis. Uji retrieval konteks panjang, presisi kode, konkurensi, swap, OOM, eviction dan p99. Jangan meluncurkan kompresi lossy tanpa uji kualitas.

## 10. Implementation Roadmap

1. **Patch lokal A–E.** Jalankan regresi dan periksa migrasi pada salinan database. Pisahkan cold start setelah deploy. Catat ukuran prompt dan pertambahan token skill.
2. **Canary F dan B.** Mulai dengan Gemma4-12B jika masih digunakan karena kontribusi historis terbesar. Cocokkan endpoint aktif terlebih dahulu. Rekam semua attempt, termasuk error dan waktu token pertama. Bandingkan jam lama dan baru pada worker sama.
3. **Shadow G–J.** Hitung keputusan alternatif tanpa mengubah request. Uji satu faktor per eksperimen. Prioritaskan awal turn, lalu state dan output ringkasan. Aktifkan pagination dan memo hanya untuk tool yang terbukti aman.
4. **K dan L bersyarat.** Gunakan tarif kontrak aktual dan versi engine deployment. Lanjutkan hanya setelah kualitas, privasi dan biaya per sukses lolos. Rollback per perubahan kode atau konfigurasi. Kolom tambahan tetap nullable.

## 11. Benchmark & Validation Strategy

Jalankan lokal dari akar repo dengan encoding cl100k_base tersedia. Skrip tidak mengirim trace untuk inference. Output berisi agregat termasuk nama model. Periksa alias lokal sebelum membagikan.

```bash
.venv/bin/python scripts/audit_inference.py --baseline
.venv/bin/python scripts/audit_inference.py
```

Gunakan `--root` ke snapshot direktori agents yang sama untuk perbandingan ketat. Saat audit, file aktif bertambah dari 27.788 menjadi 27.909 baris setelah tes. Jumlah dan total token sampel lolos tetap sama. SQL untuk mengulang sampel B pada database Token Monitor dalam mode read-only.

```sql
SELECT source, COUNT(*), SUM(prompt_tokens), SUM(completion_tokens)
FROM token_usage WHERE estimated = 0 AND duration_ms > 0
GROUP BY source ORDER BY SUM(prompt_tokens) DESC;
```

| Pengujian | Sebelum | Sesudah | Batas kesimpulan |
|---|---:|---:|---|
| Replay komponen tool cl100k | 92.702.691 | 92.293.960 | 408.731 lebih sedikit pada 148.400 kemunculan yang berubah. Termasuk history berulang. |
| Prefix identik dua build prompt dasar | 21 | 444 | Total 453 token pada kedua versi, jam berselisih satu detik. |
| Build daftar tool jalur normal tanpa prefetch | 2 | 1 | Hitungan jalur kode, bukan waktu server. |
| Fixture HTTP Anthropic input biasa 20, read 1.200, creation 200 | 20 | 1.420 | Koreksi accounting. Output 8, total benar 1.428. |
| Biaya, hit aktual, TTFT, VRAM, kualitas sesudah deploy | — | — | Belum diuji dengan live inference. |

Replay hanya memvariasikan format hasil tool. Normalizer HTTP mengubah tanda kutip. Untuk replay saja, skrip mencoba membaliknya, memeriksa normalisasi kembali dan kesetaraan nilai JSON, lalu menormalisasi hasil. Rekonstruksi tidak unik sehingga angka ini estimasi lokal. Runtime memadatkan sebelum normalisasi. Uji prefix membandingkan fungsi asli pada commit basis dengan patch, static prompt `stable`, agen `audit-clock`, sandbox dan artifacts aktif, builtin nonaktif, portal kosong, 1 Desember 2026 pukul 12.00.01 dan 12.00.02. Hitung panjang prefix ID token identik. Tidak ada simulasi breakpoint server.

Regresi terarah lulus 172 tes core dan 12 tes plugin. Plugin diuji pada salinan sementara agar inisialisasi singleton dan migrasi tidak menulis ke database pengguna. Cakupan termasuk request budget, active context, sesi skill, pruning, prefetch, fallback client, provider, migrasi dan hit rate. Ini bukan seluruh suite atau evaluasi reasoning.

### Desain eksperimen live

- Pasangkan tugas dan seed jika tersedia. Pisahkan namespace kontrol dan kandidat, acak urutan, catat model, revisi, template, hardware, konkurensi, panjang awal, suhu dan TTL. Jalankan cold, warm dalam turn, warm lintas turn dan sesudah idle. Hindari replay mutasi nyata atau pengiriman trace privat ke provider lain.
- Skenario meliputi chat pendek, debugging banyak tool, skill restore/unload, hasil panjang berisi bukti terakhir, pergantian hak akses, summary/CMP, delegasi, timeout, fallback, cancellation dan dua sesi dengan isi bertentangan. Gunakan fixture yang diizinkan dan evaluator deterministik proyek diikuti review buta untuk kualitas jawaban.
- Hubungkan `task_id → turn_id → attempt_id → parent_attempt_id` di runtime, loop dan client. Simpan metadata minimal, bukan isi. Ukur durasi monotonic dari enqueue sampai respons final termasuk antrean dan tool. TTFT dari dispatch sampai delta teks terlihat pertama, pisahkan reasoning dan tool-only. Untuk nonstream catat TTFT tidak tersedia. Ukur p50/p95 dan confidence interval berpasangan per tugas.
- Untuk request dengan read valid, hit request = jumlah read positif / jumlah request terukur. Hit token = jumlah read / jumlah input terukur. Input tanpa read = prompt − read, termasuk write jika ada. Laporkan coverage. Catat write per TTL jika tersedia. Hitung pertumbuhan terhadap awal turn dan call sebelumnya, juga per blok sebelum normalisasi.
- Untuk bucket saling lepas, biaya = `(regular × tarif_input + read × tarif_read + Σ(write_ttl × tarif_ttl) + output × tarif_output) / 1.000.000` bila tarif per juta. Hindari menghitung reasoning dua kali. Biaya tambahan, model tanpa harga dan waktu GPU lokal dilaporkan terpisah. Dashboard saat ini masih memakai tarif input/output sederhana. Belum ada rincian tarif aktual per TTL.
- Success rate = tugas yang memenuhi rubrik / seluruh tugas valid yang dicoba. Token dan biaya per sukses memakai seluruh attempt, retry, anak dan pekerjaan background teratribusi dibagi jumlah sukses. Jika tidak ada sukses, laporkan tidak terdefinisi. Pisahkan biaya pekerjaan yang tidak bisa diatribusikan. Evaluasi kegagalan, bukti hilang, tool invalid, hasil tes, keamanan dan akses antar-sesi. Tolak rollout jika ada kebocoran atau pelanggaran guard. Tetapkan batas noninferioritas kualitas sebelum uji dan tahan rollout bila sampel belum meyakinkan.

## 12. Risks and Trade-offs

Prefix 10.000 token yang sudah tersimpan dapat lebih murah dari penulisan ulang 8.000 token jika `10.000 × tarif_read < 8.000 × tarif_input`. Ini ilustrasi, bukan harga provider. Bandingkan biaya sepanjang sisa tugas, termasuk warm-up dan risiko overflow. Retensi panjang menambah risiko privasi dan tekanan memori. Kompaksi agresif dapat membuang bukti atau menambah pengambilan ulang. Skill stabil bisa menambah input. JSON ringkas mengubah tokenisasi dan menambah CPU. Revisi prompt, sistem, schema atau model dapat memicu miss awal.

## 13. Long-Term Optimization Strategy

Pertahankan corpus regresi sintetis berversi dan snapshot agregat per rilis. Pantau biaya per sukses beserta cakupan cache, p95 TTFT, kegagalan tugas dan eviction per model. Tinjau ulang harga serta kapabilitas ketika endpoint berubah. Lakukan review per sumber jika biaya naik, terutama awal turn, summarizer dan delegasi. Gunakan hasil uji untuk memilih kebijakan per workload. Hindari target hit rate tunggal yang mendorong penambahan konteks tanpa manfaat.
