# Szaby MP4 Videó Stúdió

Hibrid Python (`bottle`) + WebAssembly (`ffmpeg.wasm`) alkalmazás, amely feltöltött hangfájlokból (`.mp3`, `.m4a`, `.webm`, `.opus`, `.wav`, `.ogg`, `.flac`, `.aac`) vagy Suno linkekből (dal, megosztás, lejátszási lista) azonnal `.mp4` videót készít a borítóképpel — vagy eredeti Suno hangként (`.m4a`/`.webm`) menti el.

## Működési módok

1. **Helyi futtatás (`python3 app.py`)**: A szerver natív `ffmpeg`-gel konvertál `http://127.0.0.1:8080` címen.
2. **Vercel (`vercel.json` + `app.py`)**: A Vercel natívan futtatja az `app.py` WSGI alkalmazást; a szerverless végpontok CORS-proxyként kezelik a Suno metaadat-, kulcs- és `Range`-darabolt CDN-lekéréseket (`/api/suno/*`), míg a visszafejtés (`Web Crypto API`) és az MP4-kódolás (`ffmpeg.wasm`) teljes egészében a felhasználó böngészőjében fut.
3. **GitHub Pages + Külső Proxy**: A `static/` mappa önállóan is hosztolható GitHub Pages-en — helyi hangfájlok konvertálása proxy nélkül működik, Suno linkekhez pedig a `Haladó beállítások` alatt megadható a Vercel Proxy URL.

## Végpontok

- `GET /` — Webes felület (`Készítette: Szaby` lábléccel)
- `GET /vendor/<filepath>` — Helyi `@ffmpeg/ffmpeg` ESM worker fájlok
- `GET /api/capabilities` — Szerveroldali FFmpeg / proxy képességek lekérdezése
- `POST /api/suno/inspect` — Suno link elemzése, dalok listázása borítóval, szöveggel és forrásokkal
- `POST /api/suno/lyrics` — Szinkronizált Suno dalszöveg (`aligned_lyrics/v2`) és nyers szöveg lekérése
- `POST /api/suno/rights` — Suno lejátszási kulcs proxy (`/api/mango/rights`)
- `GET /api/suno/cdn` — Biztonságos, `Range`-támogatott Suno/CloudFront CDN proxy (redirect-tiltással)
- `POST /api/convert` — Helyi szerveroldali konvertálás (választható képaránnyal, karaoke/élő szövegírás/klasszikus ASS felirat-égetéssel)
- `GET /api/status/<job_id>` — Élő állapot és előrehaladás
- `GET /preview/<job_id>` / `GET /download/<job_id>` / `DELETE /api/job/<job_id>`

## Offline teszt

```bash
python3 -m unittest test_app.py -v
```
