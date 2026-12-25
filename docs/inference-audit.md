# Audit inference Evonic

Dokumen ini menjelaskan metode audit dan eksperimen sintetis. Statistik penggunaan deployment dan identitas model internal tidak dipublikasikan.

## 1. Executive Summary

**Prioritaskan penggunaan ulang konteks di awal turn.** Bandingkan request pertama dengan iterasi yang hanya menambahkan pesan. Perubahan jam, state, atau daftar tool di depan konteks dapat menghalangi penggunaan ulang prefix.

Pisahkan jam otomatis, pertahankan instruksi skill aktif, bangun daftar tool sekali per turn dan padatkan JSON tanpa mengubah nilai. Ukur token, biaya, TTFT, memori dan kualitas secara terpisah. Lihat [uji prefix](inference-benchmark-turn-prefix.md), [seleksi tool](inference-benchmark-tool-exposure.md) dan [hasil tool](inference-benchmark-tool-results.md).

## 2. Current Architecture Analysis

1. `backend/agent_runtime/runtime.py` menerima pesan, menangani perintah lokal, antrean dan interupsi, memilih sesi serta jalur CMP. Epoch menghalangi pemakaian riwayat yang telah dihapus.
2. `prefetch.py` atau `context.py` membangun prompt, tool sesuai kanal/sesi dan riwayat. Sumber meliputi SYSTEM.md, KB, EvoMem, skill, variabel, instruksi workspace, identitas, ringkasan serta ekor JSONL atau SQLite. Cache string per agen dan prefetch Python menghemat pekerjaan lokal. Keduanya tidak menyimpan KV model.
3. `llm_loop.py::run_tool_loop` memulihkan skill sesi, merender state, memeriksa injeksi, memperbaiki pasangan tool, memilih schema, lalu menjalankan `active_context.py`. Default kode memakai enforced, dua kelompok terbaru, ambang berbasis kapasitas 85% atau fallback 12.000 token. Konfigurasi runtime bisa berbeda.
4. `request_budget.py::plan_request` mengkalibrasi estimasi terhadap prompt provider, mencadangkan output dan membatasi konteks. `EffectiveRequest` membedakan payload awal, retry dan fallback. `llm_client.py` menormalisasi pesan, termasuk menggabungkan system di depan untuk template ketat. Sebagian adapter memakai jalur CLI/Responses sendiri.
5. Tool dijalankan sesuai guard, approval dan kemampuan paralel. Setelah redaksi, DB/chatlog menyimpan hasil penuh. Jalur model melewati RTK, penyaringan base64 dan batas panjang. Loop berakhir melalui respons, gate, stop, penanganan error atau batas iterasi. Ringkasan, pemrosesan pengetahuan dan prefetch bisa menambah pekerjaan setelah jawaban.
6. `llm_usage_events.py` mengirim event ke Token Monitor. Jika arsip aktif, loop merekam request berhasil. Retry gagal, fallback internal, biaya eksternal dan seluruh proses background tidak selalu tampak di trace utama.

## 3. Token Consumption Breakdown

**Sampel A, trace.** Pilih baris dengan model teridentifikasi, messages, prompt positif dari `response.usage` serta durasi positif. Keluarkan fixture `fallback-model`. Satu segmen mencakup baris berurutan dalam satu file dengan agent, sesi dan turn yang sama. Baris terlewat memutus segmen. Ukur cakupan cache terpisah dari hit rate. Segmentasi tidak membuktikan keberhasilan tugas.

Bandingkan median dan p95 durasi serta ukuran prompt untuk request pertama dan lanjutan. Ukur delta terhadap request sebelumnya dan awal segmen. Segmen panjang menyumbang lebih banyak observasi.

Hitung token `cl100k_base` per bagian untuk system, user, assistant, tool, riwayat reasoning, schema dan panggilan fungsi. Sertakan pengiriman ulang. Serialisasi schema dan panggilan dengan `json.dumps`. Gambar, pembungkus template dan bagian nonteks bisa membuat estimasi berbeda dari tagihan.

**Sampel B, Token Monitor.** Gunakan kueri baca saja pada bagian 11. Kelompokkan input dan output menurut sumber, termasuk agent utama, pengelola pengetahuan, explorer, CMP, ringkasan dan memori. Hindari menjumlahkan sampel A dan B karena keduanya dapat mencakup request yang sama.

Ukur overhead delegasi pada tugas sebanding dengan dan tanpa delegasi. Untuk memisahkan kontribusi skill, KB, plan dan identitas, ukur sebelum blok system digabungkan.

## 4. KV Cache & Prompt Caching Audit

| Sasaran | Ukuran benar | Interpretasi |
|---|---|---|
| Token | Input dan output logis | Cache hit tetap memakai jendela konteks. |
| Biaya | Baca, tulis, input biasa, output per SKU | Diskon dan harga tulis bergantung kontrak. |
| Prefill | prompt_n, prompt_ms atau metrik engine | Bandingkan komputasi prefix dengan dan tanpa cache read. |
| Memori KV | Blok aktif, kapasitas, eviction, byte per perangkat | Reuse bisa memperpanjang residensi. Token API tidak mengukur VRAM. |
| Latency | TTFT, decode, antrean dan end-to-end | Prefill hanya satu bagian dari latensi. |

**Provider dan engine.** Cocokkan dukungan cache dengan endpoint, versi dan konfigurasi yang sedang diuji.

- DeepSeek mendokumentasikan reuse otomatis berdasarkan prefix, batas request, prefix bersama dan interval. Pembuatan dapat memerlukan beberapa detik, pembersihan umumnya dalam hitungan jam hingga hari. Bandingkan hit/miss native dengan field kompatibel tanpa menjumlahkan keduanya. Gateway custom bisa berbeda. [DeepSeek Context Caching](https://api-docs.deepseek.com/guides/kv_cache/)
- llama.cpp menyediakan pengaturan cache prompt, slot, reuse melalui KV shifting dan tipe K/V. Cek versi binary, flag, konkurensi dan kebijakan slot sebelum tuning. Nama file bobot Q4 atau Q8 tidak menetapkan tipe KV. [llama.cpp server](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)
- OpenAI membutuhkan prefix hasil rendering yang cocok, termasuk tool dan pengaturan relevan. Batas lookup, retensi, breakpoint dan harga bergantung model. Jangan meneruskan opsi API publik secara otomatis ke Codex OAuth/CLI, OpenCode atau gateway kompatibel. [OpenAI Prompt Caching](https://developers.openai.com/api/docs/guides/prompt-caching)
- Anthropic mendukung cache_control, default lima menit dan opsi satu jam berbiaya berbeda. Urutan reuse mencakup tools, system lalu messages. Adapter HTTP Evonic belum mengirim breakpoint. Untuk trafik berulang uji breakpoint setelah blok stabil hanya jika endpoint mendukung dan panjang minimum model terpenuhi. [Claude Prompt Caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- Ollama native di Evonic memetakan prompt_eval_count dan eval_count. Jangan menurunkan jumlah hit dari durasi. Bedakan opsi KV per backend dan cache percakapan MLX. [Ollama FAQ](https://docs.ollama.com/faq)
- vLLM merupakan opsi bila server dikendalikan sendiri. Uji APC untuk prefill, paged KV untuk alokasi blok dan fragmentasi, FP8 bila perangkat dan kalibrasi mendukung, serta offload bila transfer lebih murah daripada recompute. Periksa eviction, antrean, bandwidth dan kualitas. [APC](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching/) · [Isolasi blok](https://docs.vllm.ai/en/latest/design/prefix_caching/) · [KV FP8](https://docs.vllm.ai/en/latest/features/quantization/quantized_kvcache/) · [Offloading](https://docs.vllm.ai/en/latest/configuration/engine_args/)

Tidak ada akses yang diasumsikan ke KV internal API managed. Evonic tidak menambahkan penyimpanan KV, hasil tool atau riwayat bersama lintas sesi.

## 5. Root Cause Analysis

Kelompokkan transisi menjadi awal segmen, penambahan pesan saja, perubahan schema atau urutan tool, serta perubahan pesan system atau user. Catat blok pertama yang berubah, hit per request, hit per token dan input tanpa read untuk setiap kelompok.

Untuk dua segmen bersebelahan dengan agent, sesi, model dan tool sama, bandingkan pesan system pertama sebelum dan sesudah menghilangkan jam otomatis pada salinan analisis. Identifikasi kasus yang menjadi identik. Kendalikan jeda, routing, slot dan eviction sebelum menyimpulkan pengaruh jam terhadap cache.

## 6. Identified Inefficiencies

- Jam per detik mendahului petunjuk workspace, perintah dan artefak. Placeholder inline dan variabel sesi juga dapat mengubah awal prompt. State, ledger, CMP dan summary yang diperbarui bisa memotong reuse karena system dikonsolidasikan di depan.
- Pada jalur tanpa prefetch, build_tools dipanggil kembali tanpa session_id. Perhitungan kedua berpotensi mengabaikan suppressor sesi. Pruning mulai iterasi ketiga dapat mengubah schema. Schema stabil bernilai tinggi walaupun panjang.
- Receipt skill menggantikan pesan yang dirujuk. Pada sesi yang dipulihkan model dapat kehilangan satu-satunya instruksi. use_skill juga dapat mengulangi system_md di hasil tool. Jangan hapus salinan terakhir saat kompaksi.
- Bandingkan objek `function` setelah pengurutan key untuk mendeteksi pengulangan dalam segmen. Bedakan polling, verifikasi dan mutasi dari pembacaan berulang. Kemiripan semantik reasoning membutuhkan evaluasi tersendiri.
- Estimator lokal tidak sepenuhnya menghitung reasoning_content, gambar dan chat template. Estimasi event yang kehilangan usage sebelumnya juga melewatkan schema dan argumen. Token Monitor lama menghitung biaya dari input/output biasa dan menyebut selisih prompt-read sebagai billable_input_tokens. Read dapat tetap ditagih.

## 7. Prioritized Optimization Matrix

Dampak adalah prioritas rekayasa untuk diuji pada workload yang representatif. Kompleksitas dan risiko relatif terhadap harness sekarang.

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

Di `llm_client.py` dan server llama.cpp, kelompokkan `(model, template_version, session_epoch, worker, idle_bucket)` lalu bandingkan request sesi sama pada worker sama dan berbeda. Lihat log slot tanpa prompt. Periksa cache_prompt, ukuran slot, eviction dan konkurensi. Ukur input tanpa read pada awal turn. Manfaat biaya bergantung tarif atau pengurangan waktu compute lokal. Jangan mengunci slot lintas pengguna atau meneruskan ID mentah ke endpoint asing. Uji satu klien lalu konkurensi produksi dan p95 antrean. Batalkan affinity bila pemerataan beban memburuk.

### G — State, schema dan kompaksi

Di `agent_state.py::render`, `active_context.py`, `request_budget.py` dan `llm_loop.py::_prune_tools`, simulasikan `keep = fits_with_reserve and cost_keep <= cost_rewrite`. Jangan pernah menahan pembaruan izin atau status tugas. Stabilkan bagian plan yang identik, gunakan lazy load sesuai manifest dan pertahankan schema selama fase tugas bila muat. Hindari mengganti ledger terus-menerus dengan dua ambang terpisah untuk masuk dan keluar kompaksi. Snapshot hanya diperbarui saat batas, perubahan kemampuan atau fase. Ukur input tanpa read yang terkait perubahan state dan tool. Verifikasi rasio read, ukuran ledger, JSON valid, alat terlambat tersedia, overflow, task recall dan loop panjang. Jangan mengurangi reasoning_content yang disyaratkan provider.

### H — Tool besar dan pengulangan

Di `backend/tools/`, `llm_tool_executor.py` dan `llm_loop.py`, gunakan `read(path, offset, limit, revision)` dengan jumlah total, cursor dan referensi hasil yang hanya bisa dibuka pemilik sesi setelah pemeriksaan akses. Prioritaskan filter sebelum serialisasi. Memoisasi per turn hanya untuk read deterministik dengan versi sumber identik. Batalkan saat mutasi, perubahan izin atau epoch. Gabungkan pembacaan independen melalui executor paralel yang ada. Jangan memoize polling, secret, eksekusi shell, mutasi atau pemeriksaan sesudah perubahan. Hasil lebih kecil mengurangi input berulang tetapi pagination dapat menambah call. Bandingkan total call, byte, TTFT, jawaban pada informasi halaman akhir dan isolasi referensi. Identifikasi pengulangan yang aman untuk dilewati terlebih dahulu.

### I — Memori dan ringkasan

Di `summarizer.py`, `summary_compactor.py`, `evomem_client.py` dan `cmp/compactor.py`, terapkan pemeriksaan `if last_summarized_id == eligible_tail_id: skip` sebelum antrean dan setelah lock bila belum dicakup watermark jalur terkait. Uji ringkasan delta untuk pesan baru dengan ledger keputusan, batasan, entitas dan bukti. Ambil detail KB melalui retrieval berizin, stabilkan urutan skor seri dan simpan referensi sumber. Jangan memasukkan pesan no_memory. Delta dapat mengurangi decode, tetapi ringkasan baru mengubah prefix. Uji LongMemEval, CMP, recall entitas, bukti, URL, instruksi bertentangan dan pemulihan setelah clear.

### J — Orkestrasi

`llm_client.py::chat_completion` dan loop punya jalur fallback. Catat `attempt_key=(target, payload_digest, error_class, epoch)` dalam satu tugas dan telusuri duplikasi sebelum membatasi retry. Error bentuk memerlukan perubahan request. Pertahankan retry transient terbatas dan penghentian stop. Gunakan guard loop yang ada serta verifikasi deterministik untuk schema, status file dan hasil tes. Jika bukti selesai dan gate terpenuhi, hindari nudge tambahan. Di `task_classifier.py`, `subagent_manager.py` dan `explorer.py`, pilih budget dari risiko, sisa konteks dan kebutuhan verifikasi. Delegasikan hanya pekerjaan independen dengan brief, cakupan izin, referensi dan kriteria selesai. Kembalikan bukti ringkas. Hindari pergantian model di tengah prefix hangat kecuali perlu eskalasi. Uji biaya gabungan induk-anak, duplikasi, kegagalan transient, stop dini dan tugas kompleks. Satu call yang benar-benar dihindari menghemat input berbobot cache dan output call itu.

### K — Konfigurasi provider

`llm_client.py` dan adapter provider perlu capability eksplisit per endpoint. Contoh eksperimen Anthropic adalah `stable_block["cache_control"] = {"type": "ephemeral"}` pada blok kompatibel setelah pemisahan instruksi. Untuk OpenAI gunakan opsi routing/retensi hanya bila model mendukung. Jangan menambahkan field asing ke gateway. Bandingkan biaya tulis dan baca dengan kontrol tanpa breakpoint, termasuk cold start dan jeda panjang. Risiko biaya tulis berlebih dan retensi ditangani dengan opt-in serta batas isolasi. Jangan melakukan warm-up berbayar tanpa manfaat terukur.

### L — Memori KV

Pada server yang dikelola sendiri ukur `active_blocks * bytes_per_block` dan byte teralokasi terpisah. Untuk attention standar, estimasi kasar KV per token adalah `2 × layers × kv_heads × head_dim × bytes_per_element` sebelum overhead. Jangan gunakan langsung untuk MLA, hybrid atau sliding window. Bandingkan baseline, paged allocation/APC, tipe KV yang didukung, lalu offload satu per satu. Gunakan salt terisolasi per batas kepercayaan bila didukung. Potensi berupa kapasitas atau throughput, tanpa pengurangan token logis. Uji retrieval konteks panjang, presisi kode, konkurensi, swap, OOM, eviction dan p99. Jangan meluncurkan kompresi lossy tanpa uji kualitas.

## 10. Implementation Roadmap

1. **Patch lokal A–E.** Jalankan regresi dan periksa migrasi pada salinan database. Pisahkan cold start setelah deploy. Catat ukuran prompt dan pertambahan token skill.
2. **Canary F dan B.** Mulai dengan model yang mewakili workload target. Rekam semua attempt, termasuk error dan waktu token pertama. Bandingkan jam lama dan baru pada worker sama.
3. **Shadow G–J.** Hitung keputusan alternatif tanpa mengubah request. Uji satu faktor per eksperimen. Prioritaskan awal turn, lalu state dan output ringkasan. Aktifkan pagination dan memo hanya untuk tool yang terbukti aman.
4. **K dan L bersyarat.** Gunakan tarif kontrak aktual dan versi engine deployment. Lanjutkan hanya setelah kualitas, privasi dan biaya per sukses lolos. Rollback per perubahan kode atau konfigurasi. Kolom tambahan tetap nullable.

## 11. Benchmark & Validation Strategy

Jalankan lokal dari akar repo dengan encoding cl100k_base tersedia. Skrip tidak mengirim trace untuk inference. Label model dan jenis agent diberi nomor dalam setiap eksekusi. Simpan laporan penggunaan operasional di luar repositori.

```bash
.venv/bin/python scripts/audit_inference.py --baseline
.venv/bin/python scripts/audit_inference.py
```

Gunakan `--root` untuk membandingkan snapshot arsip yang sama. Ulangi sampel B dengan kueri baca saja berikut pada database Token Monitor.

```sql
SELECT source, COUNT(*), SUM(prompt_tokens), SUM(completion_tokens)
FROM token_usage WHERE estimated = 0 AND duration_ms > 0
GROUP BY source ORDER BY SUM(prompt_tokens) DESC;
```

| Pengujian | Sebelum | Sesudah | Batas kesimpulan |
|---|---:|---:|---|
| Prefix identik dua build prompt dasar | 21 | 444 | Total 453 token pada kedua versi, jam berselisih satu detik. |
| Build daftar tool jalur normal tanpa prefetch | 2 | 1 | Hitungan jalur kode, bukan waktu server. |
| Fixture HTTP Anthropic input biasa 20, read 1.200, creation 200 | 20 | 1.420 | Koreksi accounting. Output 8, total benar 1.428. |
| Biaya, hit aktual, TTFT, VRAM, kualitas sesudah deploy | — | — | Belum diuji dengan live inference. |

Replay memvariasikan format hasil tool. Untuk menguji kesetaraan nilai JSON, balikkan normalisasi tanda kutip pada salinan lalu pastikan normalisasi ulang menghasilkan input semula. Rekonstruksi tidak selalu unik. Uji prefix memakai prompt sintetis tetap, artefak aktif, built-in nonaktif, portal kosong dan dua jam uji berselisih satu detik. Hitung prefix ID token yang identik tanpa menyimpulkan hit server.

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
