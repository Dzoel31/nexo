# Monitoring project melalui GitHub Webhook

Gateway FastAPI Nexo menerima webhook pada endpoint `POST /nexo/webhook`. GitHub mengirimkan nama event melalui header `X-GitHub-Event`, ID delivery melalui `X-GitHub-Delivery`, dan signature melalui `X-Hub-Signature-256`. Nexo memverifikasi signature dengan `GITHUB_SECRET` sebelum membaca payload.

Setiap payload disimpan ke `data/payloads/<event>.json` untuk analisis dan debugging. Payload untuk `push`, `pull_request`, `release`, dan `workflow_run` divalidasi dengan schema masing-masing. Efek samping seperti notifikasi Discord dan pemanggilan Portainer dicatat sebagai job persistent di PostgreSQL sebelum gateway mengakui delivery. Worker menjalankan job dengan retry bertahap dan dapat mengambil kembali job yang lease-nya kedaluwarsa setelah restart.

```mermaid
sequenceDiagram
    participant GitHub
    participant Gateway as FastAPI /nexo/webhook
    participant Schema as Event schema
    participant Config as projects.json
    participant Template as Jinja template
    participant DB as PostgreSQL outbox
    participant Worker as Outbox worker
    participant Cog as WebhookDeployCog
    participant Discord
    participant Portainer

    GitHub->>Gateway: POST event + signature
    Gateway->>Gateway: Verifikasi HMAC dan parse JSON
    Gateway->>Gateway: Simpan payload ke data/payloads
    Gateway->>Schema: Validasi push, PR, release, atau workflow_run
    Gateway->>Gateway: Filter action yang relevan
    Gateway->>Config: Cari repository dan channel tujuan
    Gateway->>Template: Render pesan Discord
    Template-->>Gateway: Payload content/embed/buttons
    Gateway->>DB: Simpan job idempotent
    Gateway-->>GitHub: Acknowledge setelah job tersimpan
    Worker->>DB: Claim job dengan lease
    Worker->>Cog: Jalankan efek terjadwal
    Cog->>Discord: Kirim notifikasi
    opt Event deployment berhasil
        Cog->>Portainer: POST Portainer webhook
        Portainer-->>Cog: Status redeploy
        Cog->>Discord: Kirim status deployment
    end
    Worker->>DB: Tandai sent, retry, atau failed
```

## Event yang diproses

- `push`: diproses jika payload memiliki commit atau head commit.
- `pull_request`: diproses untuk opened, closed, reopened, synchronize, ready for review, converted to draft.
- `release`: diproses untuk released dan prereleased.
- `workflow_run`: diproses ketika action `completed` dan conclusion tersedia.
- `ping`: mengirim konfirmasi bahwa koneksi webhook berhasil.

Template memilih channel dan gaya pesan berdasarkan repository pada `config/projects.json`. Konfigurasi dapat memuat `discord_channel_id`, `discord_role_id`, judul, emoji, dan URL Portainer. Release yang sudah diterbitkan diarahkan ke channel release notes; prerelease dan event project diarahkan ke channel project atau devlog sesuai konfigurasi.

## Routing repository dinamis

`config/projects.json` menjadi konfigurasi bawaan yang dilacak di Git. Override yang dibuat dari Discord disimpan di `data/github_project_overrides.json`; direktori `data` dipasang sebagai Docker volume, sehingga perubahan tetap ada setelah container dibuat ulang tanpa commit konfigurasi ke repository.

Penghapusan `title`, `team_name`, atau `emoji` disimpan sebagai daftar `cleared_fields` pada override repository. Daftar ini diterapkan setelah merge agar nilai bawaan tidak muncul kembali. Mengisi nilai baru menghapus penanda field tersebut; reset menghapus override beserta penandanya dan memulihkan bawaan. `cleared_fields` hanya boleh memuat tiga nama metadata tersebut dan tidak disertakan dalam konfigurasi efektif yang dikembalikan API.

Route internal `ksm-aiot-upnvj/plan` menggunakan role Staff-Core (`1492049177876893836`) dengan `mention_mode: role`. Nilai legacy `@here` khusus route ini dikonversi saat dibaca dan disimpan sebagai ID numerik pada update berikutnya. Pembacaan tidak menulis file; override role numerik dan mode mention eksplisit tetap dipertahankan. Input role baru tetap harus berupa ID numerik.

Command `/github-repo` hanya dapat digunakan oleh Administrator, pemilik server, atau anggota dengan role `Leader`, `Co-Leader`, `Staff-Core`, maupun `Admin`:

- `/github-repo list` dan `/github-repo show` membaca konfigurasi efektif.
- `/github-repo add` menambahkan routing untuk `owner/repository` baru. Field tambahan `team_name`, `title`, dan `emoji` dapat diisi; title dan emoji digunakan pada notifikasi deploy sukses.
- `/github-repo update` mengubah channel, role, mode mention, `team_name`, `title`, atau `emoji`. Gunakan opsi `clear_*` untuk menghapus nilai metadata.
- `/github-repo delete` menonaktifkan routing. Jika repo ada di konfigurasi bawaan, penonaktifan disimpan sebagai tombstone agar tidak aktif kembali.
- `/github-repo reset` menghapus override dan memulihkan konfigurasi bawaan jika tersedia.
- `/github-repo set-alert-channel` mengatur tujuan alert repo baru. Default-nya menggunakan channel repo Nexo di `projects.json`; `/github-repo reset-alert-channel` memulihkan default tersebut.

Mode mention dapat berupa `none`, `role`, atau `everyone`. `everyone` harus dipilih secara eksplisit; mode `role` hanya mengizinkan role yang dikonfigurasi.

Event GitHub `repository` dengan action `created` mengirim alert ke channel alert jika repo belum memiliki channel routing. Action `deleted` mengirim alert repository yang dihapus ke channel yang sama; konfigurasi Nexo tidak otomatis ikut dihapus. Event biasa dari repo tanpa routing disimpan untuk diagnostik lalu diabaikan, tanpa fallback ke devlog. Pengiriman alert mengikuti deduplikasi delivery webhook yang sudah digunakan gateway.

Pada webhook GitHub tingkat organisasi, aktifkan event **Repositories** untuk menerima pembuatan repository. Event **Create** berbeda: itu untuk branch atau tag. Implementasikan dan deploy handler Nexo terlebih dahulu sebelum mencentang **Repositories** agar event baru tidak masuk sebagai event yang belum didukung.

Dokumentasi memiliki lifecycle sendiri: workflow `Deploy Documentation` membangun dan menerbitkan GitHub Pages. Setelah workflow dokumentasi berhasil, Nexo hanya mengirim pengumuman dokumentasi; event ini tidak memanggil Portainer dan tidak me-redeploy container Nexo. Ini memungkinkan docs terbit tanpa menunggu deployment aplikasi.

Workflow lain yang berhasil dan namanya terlihat seperti build/push image, Docker, publish image, atau deploy dapat diklasifikasikan sebagai CD. Hanya event CD tersebut yang memanggil Portainer webhook project setelah notifikasi/status deployment diproses. Pencocokan nama dokumentasi menggunakan kata utuh seperti `docs`, `documentation`, atau `pages`, sehingga `Docker` tidak salah diklasifikasikan sebagai dokumentasi.

GitHub harus diarahkan ke URL publik aplikasi, misalnya:

```text
https://domain-anda.example/nexo/webhook
```

Aktifkan event yang diperlukan pada pengaturan webhook repository dan gunakan secret yang sama dengan `GITHUB_SECRET`. Gunakan endpoint `GET /nexo/health/live` untuk memeriksa proses HTTP, `GET /nexo/health/ready` untuk kesiapan bot, database, dan outbox worker, serta `/metrics` untuk metrik Prometheus. `GET /nexo/health` tetap menjadi alias readiness.
