# Cara kerja chatbot LLM

Percakapan dapat dimulai dengan mention atau `/ask`. Nexo memeriksa kesehatan provider LLM, menaruh pertanyaan ke `message_queue`, lalu memberi tahu posisi antrean jika ada permintaan lain. Satu worker mengambil item antrean dan memakai lock bot agar pemrosesan berjalan teratur.

Posisi antrean adalah snapshot saat permintaan diterima. Worker mengubah
status permintaan aktif menjadi thinking tanpa memperbarui posisi pesan lain.
Untuk `/summarize`, log mencatat jumlah pesan yang diminta dan diperiksa,
perkiraan token seluruh cakupan, budget input aman, jumlah pesan utuh yang
dimasukkan, serta token aktual dari provider jika tersedia. Jika batas konteks
membatasi cakupan, respons menyebut jumlah pesan yang benar-benar diringkas.

Sebelum worker dipakai, Nexo memuat system prompt dari `prompts/system_prompt.md`, mengambil daftar tools MCP melalui SSE, menggabungkannya dengan local Discord tools, lalu membersihkan schema JSON agar ukuran konteks lebih kecil. Riwayat percakapan dibaca dari database dengan scope pasangan pengguna dan channel. Pesan dari channel atau pengguna lain tidak ikut menjadi konteks conversation tersebut.

```mermaid
sequenceDiagram
    actor User as Pengguna
    participant Discord
    participant Queue as Message queue
    participant Agent as Agent worker
    participant LLM as LLM API
    participant Tool as Local/MCP tool
    participant DB as Conversation DB

    User->>Discord: Mention atau /ask
    Discord->>Queue: Simpan pertanyaan
    Agent->>DB: Ambil riwayat turn lengkap
    Agent->>LLM: Kirim prompt, konteks, dan function tools
    alt Model meminta tool
        LLM-->>Agent: Tool call + argumen
        Agent->>Tool: Jalankan handler
        Tool-->>Agent: Hasil tool
        Agent->>LLM: Kirim hasil tool
    end
    LLM-->>Agent: Jawaban akhir
    Agent-->>Discord: Kirim jawaban lengkap sebagai embed/file
    Discord-->>Agent: Pengiriman berhasil
    Agent->>DB: Simpan user dan assistant dalam satu transaksi
```

Model memilih tool berdasarkan intent. Misalnya, pertanyaan tentang anggota voice channel dapat memanggil `list_voice_channel_members`, sedangkan permintaan membuat event dapat memanggil `schedule_discord_event`. Beberapa tool dalam satu putaran LLM dapat diminta sekaligus. Nexo mengeksekusi panggilan yang bersebelahan secara paralel hanya jika tool tersebut secara eksplisit ditandai read-only. Tool yang mengubah data dan tool MCP tanpa metadata read-only tetap dijalankan berurutan sesuai urutan panggilan model.

Untuk pertanyaan yang membutuhkan informasi terkini atau sumber publik, Nexo dapat memanggil tool lokal `web_search` yang menggunakan DDGS. Pencarian mengembalikan paling banyak lima judul, URL, dan cuplikan pendek; Nexo tidak membuka isi halaman penuh. Pencarian dijalankan di thread agar operasi sinkron tidak memblokir event loop Discord. Isi hasil pencarian dianggap data eksternal yang tidak tepercaya dan tidak boleh diikuti sebagai instruksi. Jika memakai hasil pencarian, Nexo diarahkan menaruh tautan Markdown tepat setelah klaim yang didukung, misalnya `[IPB](https://digitani.ipb.ac.id/merawat-kangkung-hidroponik-begini-cara-praktisnya/)`, memakai URL hasil pencarian apa adanya. Pengguna dapat membuka tautan sumber untuk memeriksa konteks lengkapnya. Ketersediaan pencarian bergantung pada akses keluar HTTPS dari container Nexo dan layanan pencarian yang dipakai DDGS.

Jawaban ditampilkan sebagai embed Discord dengan durasi proses dan informasi token jika provider mengembalikannya. Jika LLM atau tool gagal, pengguna menerima pesan error dan kegagalan dicatat melalui logger.

## Provider LLM

`LLM_BASE_URL` harus menunjuk ke endpoint OpenAI-compatible provider, misalnya:

```env
# Azure OpenAI-compatible endpoint
LLM_BASE_URL=https://latihan-azure-1.services.ai.azure.com/openai/v1
LLM_API_KEY=your-api-key
LLM_MODEL_NAME=your-deployed-model
```

Untuk LiteLLM, `LLM_BASE_URL` dapat memakai route standar antar-container
`http://litellm-gateway:4000/v1` atau route ber-prefix seperti
`https://aiot.fik.upnvj.ac.id/gateway/v1` maupun
`https://aiot.fik.upnvj.ac.id/gateway`. Nexo meminta metadata di
`/v1/model/info?model=<LLM_MODEL_NAME>` (prefix gateway tetap dipertahankan),
memakai `model_info.max_input_tokens` untuk batas input model dan
`litellm_params.tokenizer_with_hf_repo` untuk tokenizer. `TOTAL_CONTEXT_WINDOW`
menjadi batas maksimum Nexo: metadata provider dapat menurunkan batas efektif,
tetapi tidak dapat menaikkannya. Jika metadata batas input tidak tersedia,
Nexo memakai nilai tersebut sebagai fallback.
Azure memakai base URL
`/openai/v1` dan tidak diperlakukan sebagai LiteLLM. Untuk tokenizer gated atau
private di Hugging Face, sediakan `HF_TOKEN` read-only secara terpisah dari
`LLM_API_KEY`. Jika tokenizer gagal dimuat, Nexo memakai perkiraan karakter dan
tidak mengulang unduhan gagal pada setiap pesan selama proses yang sama.
Set `HF_HUB_OFFLINE=true` jika tokenizer sudah tersedia di cache dan Nexo harus
berjalan tanpa akses jaringan ke Hugging Face.

Status provider memanggil endpoint `/models` melalui library `openai` /
`AsyncOpenAI`. Dengan begitu, pengecekan tidak perlu menghasilkan output model
dan tidak bergantung pada endpoint `/health` khusus llama.cpp.

Setelah Discord bot siap, Nexo juga mengirim satu inference warm-up dengan prompt
system Nexo dan batas 50 token keluaran. Ini membantu provider memuat model sebelum
permintaan pengguna pertama. Warm-up berjalan sekali per proses, memakai lock
LLM agar tidak bersamaan dengan pekerjaan antrean, dan mencatat jenis serta
teks error jika gagal, sesuai konfigurasi debugging warm-up saat ini. Request kecil ini dapat tetap dihitung sebagai penggunaan
provider. Warm-up startup tidak mencegah model dimuat ulang jika provider
melepasnya setelah idle.


## Riwayat, compaction, dan pengiriman jawaban

Pesan pengguna asli dan jawaban final disimpan sebagai satu turn setelah
pengiriman Discord berhasil. Snapshot percakapan grup hanya digunakan untuk
inference saat itu. ID pesan asal dipakai untuk menghindari pengulangan sumber
yang sama antara riwayat database dan snapshot. Pesan status thinking, antrean,
dan cooldown milik bot tidak dimasukkan; teks embed jawaban Nexo dibaca sebagai
isi percakapan. Pembacaan snapshot dibatasi maksimal 50 pesan untuk memilih
hingga 10 pesan yang relevan.

Riwayat dipilih dan dipangkas per turn utuh. Rangkaian tool call dan hasilnya
pada request aktif tetap dipertahankan. Pembaca riwayat lama mengekstrak pesan
asli dari wrapper Nexo yang dikenal tanpa menulis ulang atau mereset database.
Riwayat lama yang tidak memiliki ID asal belum bisa dideduplikasi berdasarkan
ID; sesi baru atau reset eksplisit pengguna memberikan pemetaan ID lengkap.

Compaction berjalan di background dengan maksimal satu task per pasangan
pengguna/channel dalam satu proses. Summary kosong, tidak valid, terpotong,
atau gagal tidak menghapus pesan. Summary valid dan penghapusan pesan yang
memang diringkas dilakukan dalam satu transaksi. Pengendalian task ini tidak
memberikan koordinasi lintas instance bot. Callback footer terikat pada
respons asal dan menjaga embed lanjutan serta attachment.

| Panjang jawaban penuh | Pengiriman |
| --- | --- |
| ≤ 4.096 karakter | Satu embed |
| > 4.096 hingga 5.000 karakter | Dua embed dalam satu pesan |
| > 5.000 karakter | Pratinjau dan file Markdown lengkap |

Nama attachment adalah `nexo-response-YYYYMMDD-HHMMSS.md`, memakai waktu WIB.
File dibuat di memori, tanpa file sementara di disk, dan buffer ditutup setelah
pengiriman selesai atau gagal. File yang sudah diunggah tetap berada di Discord.
Setiap deskripsi embed dibatasi 4.096 karakter; seluruh teks embed termasuk
judul/footer harus muat dalam 6.000 karakter. Pembagian menjaga code fence;
jika overhead format tidak muat, Nexo memakai jalur attachment lengkap.

Sebelum memakai versi ini pada database yang sudah ada, jalankan migrasi:

```powershell
uv run alembic upgrade head
```

Migrasi menambahkan kolom nullable `messages.discord_message_id` tanpa
menghapus atau mereset percakapan lama.

## Informasi inference pada respons Discord

Footer menampilkan durasi, konteks request terakhir dibandingkan batas efektif,
total output turn, dan jumlah request inference. Contoh:

```text
⚡ 3.20s • Context ≈1,646/8,192 (20%) • Output 58 • Requests 2
```

Context tidak menjumlahkan input semua request tool. Jika provider menyediakan
timings llama.cpp yang lengkap, context dihitung dari `prompt_n + cache_n +
predicted_n`. Jika tidak, `≈` menandai estimasi dari input dan output request
terakhir. Input/output yang tidak dilaporkan provider diestimasi per request
dan ditandai pada rincian; cache yang tidak dilaporkan ditulis unavailable,
bukan nol. Token cache tetap termasuk konteks.

Tombol **📊 Token details** di bawah embed membuka statistik berbahasa Inggris
tanpa paragraf penjelasan, melalui respons ephemeral hanya untuk
penekannya: input/output/cache request terakhir serta total input/output dan
jumlah request pada turn tersebut. Total input tetap dijumlahkan lintas request
untuk statistik penggunaan; bukan ukuran context window. Context menunjukkan
request terakhir sebelum background compaction, bukan jaminan payload berikutnya.

Tombol berlaku selama proses bot berjalan dan hingga 15 menit tanpa interaksi.
Setelah timeout tombol dinonaktifkan; rincian tidak dipersistenkan lintas restart.
Edit footer compaction mempertahankan tombol, embed lanjutan, dan attachment.

## Simulasi inference

Untuk membandingkan pola multi-turn tanpa menjalankan Discord atau database:

```powershell
uv run python simulate_nexo_conversation.py --dry-run
uv run python simulate_nexo_conversation.py
```

Script membandingkan prompt polos, pembungkus metadata dengan snapshot kosong,
dan snapshot channel dummy setelah deduplikasi. Payload request, respons provider,
dan hasil tool dummy disimpan di `../nexo-audit/inference/simulations/`.
Script memakai system prompt proyek serta konfigurasi LLM dari `.env`; credential
tidak disertakan dalam payload. Untuk provider yang mendukungnya, tambahkan
`--reasoning-effort none`.

Pencatatan payload sementara di runtime bot sudah dihapus setelah E2E selesai.
Log operasional, statistik inference, dan tombol Token details tetap tersedia.
