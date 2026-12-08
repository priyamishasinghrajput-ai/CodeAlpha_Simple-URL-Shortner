# Simple URL Shortener

A Flask URL shortener with SQLite storage, QR codes, expiring links, and optional
accounts.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

The service listens on `http://127.0.0.1:5000` by default. Open that address in
your browser to use the frontend. SQLite data is stored in `instance/urls.db`.
Set a stable session signing key before starting the server so accounts remain
signed in across restarts:

```powershell
$env:LINKGLE_SECRET_KEY = "Qwerty1234"
```

The page lets you create a short link, choose when it expires, view/download its
QR code, and copy it. Guest recent links are saved in that browser. Optional
accounts provide server-backed recent links across devices; short links remain
publicly redirectable until they expire.

## API

Create a short URL:

```powershell
Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:5000/api/shorten `
  -ContentType application/json `
  -Body '{"url":"https://example.com/a/long/path"}'
```

The response contains the generated `short_code` and an absolute `short_url`.
Pass `expires_in` as `1d`, `7d`, `30d`, or `never` to choose an expiration; it
defaults to `never`. Opening a short URL redirects to the original URL, and
expired links return HTTP 410. QR images are served at `/qr/<short_code>.png`.

Accounts use `POST /api/register`, `POST /api/login`, and `POST /api/logout`
with JSON `email` and `password` fields. Passwords must be at least 8 characters.
`GET /api/links` returns the signed-in account's 20 most recent links and click
counts. Guest shortening remains available without signing in.

Invalid requests return a JSON `error` with an appropriate 4xx status.

## Tests

```powershell
python -m unittest discover -s tests
```
