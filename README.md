<div align="center" width="100%">
    <img src="static/favicon/transparent.png" width="128" alt="" />
</div>

# MouseSearch
MouseSearch is a self-hosted web application that provides a clean, fast search interface for MyAnonamouse (MAM). It connects directly to the MAM API for searching and supports modular torrent client integrations (qBittorrent, Deluge, Transmission, rTorrent) for one-click downloading, bridging the gap between your favorite tracker and your download client.

> [!CAUTION]
> **IMPORTANT: MouseSearch and MyAnonamouse Rule 1.7**
>
> Following MyAnonamouse's updated policy regarding AI and LLMs,
> I can no longer recommend the use of MouseSearch with MyAnonamouse.
>
> In the interest of full transparency, MouseSearch was developed
> with AI assistance, including providing MaM API documentation
> to AI coding tools during development. As such, the current
> version of MouseSearch does not meet the stated requirements
> of Rule 1.7.
>
> **Users should discontinue using MouseSearch with MaM.
> Continued use may put your MaM account at risk of a permanent ban.**
>
> Future development is uncertain. I am considering whether a
> provider-agnostic architecture with an entirely human-developed
> MaM integration could offer a compliant path forward. However,
> no such solution has been established or confirmed as compliant.
>
> Thank you to everyone who has supported MouseSearch.
> It has been a privilege to contribute to this wonderful community.
>
> — sevenlayercookie

## Key Features

* **MAM Search:** Full-text search for torrents on MyAnonamouse.
* **MAM-Only Proxy Routing:** Route MyAnonamouse requests through an HTTP/HTTPS/SOCKS proxy while keeping the MouseSearch UI on its normal network path.
* **Advanced Filtering:** Filter by title, author, narrator, media type, language, and advanced tracker filters (e.g., Freeleech, VIP, Active).
* **Customizable Search Results:** Toggle specific columns (Series, Narrator, File Type, Seeders, etc.) to tailor the results view to your needs.
* **One-Click Downloading:** Send torrents directly to your torrent client (supports qBittorrent, Deluge, Transmission, and rTorrent), assigning a category from the UI.
* **Live Status Dashboards:**
    * View your MAM user stats (username, ratio, bonus points, etc.) directly in the app.
    * Check the connection status to both MAM and your torrent client.
* **Dynamic IP Updater:** Automatically checks your server's public IP and updates MAM's "Dynamic Seedbox IP" setting if a change is detected. This is ideal for home servers with dynamic IPs.
* **VIP Auto-Buy:** Automatically tops up your MAM VIP credit using bonus points on a configurable schedule. One-click manual top-up button also available.
* **Upload Credit Auto-Buy:** Intelligent upload credit management with multiple modes:
    * Auto-purchase when ratio falls below threshold (configurable, MAM minimum is 1.0)
    * Auto-purchase when upload buffer (uploaded - downloaded) is too low
    * **[NEW]** Auto-purchase when bonus points exceed a threshold (spends excess points to build buffer)
    * Pre-download buffer check - prevents downloads larger than available buffer and prompts for upload credit purchase
    * Manual purchase interface with preset amounts, custom whole-number GB amounts (`>= 50`), or the upstream max affordable option
* **Freeleech Tools:** VIP Freeleech awareness in search results, a bonus-store wedge purchase button in the MAM status area, a personal Freeleech wedge button in the download confirmation dialog, and an optional setting to auto-spend an existing wedge on download.
* **Enhanced Details UI:** Responsive cards, improved book details layout, a high-res cover lightbox, and a **MediaInfo Inspector** tree for viewing technical file metadata.
* **Live Torrent Polling:** After adding a torrent, the UI polls your torrent client to show its download status (e.g., "Downloading 50%", "Seeding") in real-time in results and the book details modal. Designates previously downloaded torrents as "Downloaded".
* **Send to Kindle:** Email finished e-books (EPUB/PDF/DOCX) to your Kindle's `@kindle.com` address over SMTP, like Calibre's "Email to Kindle" — via a button in the book details view, or automatically when an e-book download finishes (opt-in; each book is sent once and audiobooks are never sent). The connection test checks SMTP connectivity and authentication without sending email. Successful sending means the SMTP server accepted the message; Kindle delivery is not confirmed. Configure it under Settings → Kindle, and add the sender address to Amazon's Approved Personal Document E-mail List. With sign-in on, each person can enter their own `@kindle.com` address (and turn on automatic sending) under **Profile & preferences**; the shared address and automatic-send switch in Settings are for administrators' own downloads, and users' books never go to the shared Kindle.
* **Template-Based Organization Paths:** Define a default relative path template (e.g., `{Author}/{Title}` or `{Category}/{Genre}/{Author}/{Title}`) with token helpers and live preview in Settings.
* **[BETA] Auto-Organization:** (See details below) Automatically organizes completed audiobooks from your download folder to a clean library structure (e.g., `Author/Title/file.m4b`) using either hardlinks (instant, no space used) or file copies, with a default destination path plus optional media-type-specific destination paths.

## Technology Stack

* **Backend:** **Quart**
* **Frontend:** **Bootstrap 5** & JavaScript
* **Containerization:** **Docker**
* **APIs:** MyAnonamouse (MAM) & Modular Torrent Clients

## Progressive Web App (PWA) Support

MouseSearch is designed to be **mobile-friendly** and supports **Progressive Web App (PWA)** functionality. This means you can install and run it like a **native app** directly on your phone or desktop for an integrated user experience.

## Installation & Configuration

MouseSearch can be deployed in two ways:
1. **Docker (Recommended)** - Use the pre-built image from Docker Hub
2. **Bare Metal** - Run directly on your system using the provided launch script

---

## Installation Method 1: Docker (Recommended)

### Prerequisites

* Docker and Docker Compose

### Setup Steps

1.  Create a project directory:
    ```bash
    mkdir mousesearch && cd mousesearch
    ```

2.  (Optional) Download the example environment file:
    ```bash
    curl -o .env https://raw.githubusercontent.com/sevenlayercookie/MouseSearch/main/.env.example
    ```

3.  Copy the example Compose file:
    ```bash
    cp compose-example.yaml compose.yaml
    ```

4.  (Optional) Edit `.env` with your settings - alternatively, configure through the web interface after launch

5.  Start the application:
    ```bash
    docker compose up -d
    ```

The application will be available at `http://<your-server-ip>:5000`.

To serve MouseSearch under a reverse proxy subpath, set `ROOT_PATH=/mousesearch` in `.env` when using the example Compose file. If you use your own Compose file, pass `ROOT_PATH` through `env_file` or `environment`. Keep the prefix when forwarding requests, as shown in the [reverse proxy example](#serving-under-a-url-prefix-reverse-proxy-subpath), using port `5000` if the proxy runs on the Docker host and you kept the example port mapping. After upgrading, any nonempty `ROOT_PATH` already passed to the container takes effect. If you already pass `--root-path` in a custom Compose command, that command still controls the prefix.

---

## Installation Method 2: Bare Metal

### Prerequisites

* Python 3.12 or higher
* pip

### Setup Steps

1.  Clone this repository:
    ```bash
    git clone https://github.com/sevenlayercookie/MouseSearch.git
    cd MouseSearch
    ```

2.  Create a virtual environment:
    ```bash
    python3 -m venv .venv
    source .venv/bin/activate
    ```

3.  Install dependencies:
    ```bash
    pip install -r requirements.txt
    ```

3.  (Optional) Create your environment file:
    ```bash
    cp .env.example .env
    ```

4.  (Optional) Edit `.env` with your settings - alternatively, configure through the web interface after launch

5.  Launch the application:
    ```bash
    ./launch.sh
    ```

    Or specify a custom port:
    ```bash
    ./launch.sh --port 8080
    ```

The application will be available at `http://<your-server-ip>:5000` (or your custom port).

### Serving Under a URL Prefix (Reverse Proxy Subpath)

By default the application is served from the root of its host (`http://<your-server-ip>:5000`). If you want to serve it under a subpath behind a reverse proxy (e.g., `https://<your-domain>/mousesearch/`, common on shared seedboxes), launch it with `--root-path`:

```bash
./launch.sh --port 8080 --root-path /mousesearch
```

You can also set `ROOT_PATH=/mousesearch` in `.env` instead of passing the flag. When running behind a reverse proxy on the same machine, add `--bind 127.0.0.1` so the app is only reachable through the proxy.

Then point your reverse proxy at the app **without stripping the prefix** — the app removes it itself via the ASGI `root_path` mechanism. Example Nginx location:

```nginx
location /mousesearch/ {
    proxy_pass          http://127.0.0.1:8080;   # no trailing slash: keep the prefix
    proxy_http_version  1.1;
    proxy_set_header    Host                $http_host;
    proxy_set_header    X-Forwarded-Proto   $scheme;
    proxy_set_header    X-Forwarded-For     $proxy_add_x_forwarded_for;

    # Required for live status updates (Server-Sent Events)
    proxy_buffering     off;
    proxy_read_timeout  1h;
}
```

Notes:

* The prefix must not have a trailing slash (`/mousesearch`, not `/mousesearch/`).
* Without `--root-path`, nothing changes — the app behaves exactly as before.
* `proxy_buffering off` and the long `proxy_read_timeout` matter: MouseSearch streams live torrent status over Server-Sent Events (`/events`), which stalls behind a buffering proxy and is cut off by Nginx's default 60-second read timeout.

---

## Configuration

**Environment variables are completely optional.** You can configure all settings directly through the web interface after launching the application.

> **Settings saved in `config.json` (i.e. through the web interface) override environment values. To force env-only configuration, delete `config.json`**

### Environment Variables (`.env`)

Open the `.env` file and configure the following settings.

| Variable | Required | Description |
| :--- | :--- | :--- |
| `QUART_SECRET_KEY` | **Yes** | A long, random string for session security. You can generate one with `openssl rand -hex 32` (or just smash on the keyboard a bit) |
| `MAM_ID` | **Yes** | Your initial `mam_id` cookie value from [MyAnonamouse](https://www.myanonamouse.net/preferences/index.php?view=security). MouseSearch maintains its own session: it automatically adopts rotated `mam_id` values returned by MAM and persists the latest one. Use a session dedicated to MouseSearch so it does not share a cookie chain with other apps. |
| `ROOT_PATH` | No | URL prefix for reverse proxy deployments, such as `/mousesearch` without a trailing slash. Leave empty to serve at `/`. |
| `MAM_PROXY_ENABLED` | No | Enables the MAM-specific proxy feature. Defaults to `false`. |
| `MAM_PROXY_URL` | No | Optional outbound proxy used for MAM requests, such as `http://gluetun:8888`, `http://user:pass@proxy:8080`, or `socks5h://user:pass@proxy:1080`. |
| `MAM_PROXY_ONLY` | No | Keeps the proxy scoped to MAM traffic when `true`. Defaults to `true`. |
| `MAM_PROXY_FALLBACK_DIRECT` | No | If the configured MAM proxy is unavailable, fall back to a direct connection when `true`. Defaults to `true`. |

### MAM Proxy Routing

MouseSearch can route only MyAnonamouse traffic through a proxy while leaving the web UI reachable on its normal LAN or Docker network path. This is useful when your torrent client is behind Gluetun or another VPN/proxy gateway, but you do not want MouseSearch itself to share that network namespace.

Why this matters:

* MouseSearch depends on a valid `mam_id` cookie for MAM requests.
* Many setups also rely on MAM's Dynamic Seedbox IP update flow so downloads are allowed from the expected public IP.
* MAM download permissions are IP-sensitive: in practice, your browser session, MouseSearch, and torrent client often need to agree on which public IP is being presented to MAM.
* If MouseSearch talks to MAM from a different public IP than the rest of your stack, MAM cookie auth may still work, but downloads or Dynamic Seedbox API behavior can become inconsistent.
* A MAM-only proxy lets MouseSearch keep its UI on the normal network path while sending MAM-bound traffic through the same VPN/proxy egress as qBittorrent or another downloader.

Typical example:

```env
MAM_PROXY_ENABLED=true
MAM_PROXY_URL=http://gluetun:8888
MAM_PROXY_ONLY=true
MAM_PROXY_FALLBACK_DIRECT=true
```

Notes:

* `MAM_PROXY_ENABLED=true` turns the feature on.
* `MAM_PROXY_URL` supports `http://`, `https://`, `socks5://`, and `socks5h://`.
* Proxy auth can be embedded inline, for example `http://user:pass@gluetun:8888`.
* `MAM_PROXY_ONLY=true` keeps non-MAM traffic off the proxy.
* `MAM_PROXY_FALLBACK_DIRECT=true` allows MAM requests to fall back direct if the proxy is down. Set it to `false` if you want fail-closed behavior instead.
* If you use SOCKS and want remote DNS resolution, prefer `socks5h://` over `socks5://`.

### Torrent Client Configuration

MouseSearch supports modular torrent clients. Currently supported: **qBittorrent**, **Deluge**, **Transmission**, and **rTorrent**.

| Variable | Required | Description |
| :--- | :--- | :--- |
| `TORRENT_CLIENT_TYPE` | No | The type of torrent client (default: `qbittorrent`). Options: `qbittorrent`, `deluge`, `transmission`, `rtorrent`. |
| `TORRENT_CLIENT_URL` | **Yes** | The full URL to your torrent client WebUI (e.g., `http://192.168.1.10:8080` or `http://qbittorrent:6767` if on the same Docker network). **rTorrent is the exception** — it needs an XML-RPC endpoint, not the ruTorrent WebUI URL. See [rTorrent / ruTorrent endpoints](#rtorrent--rutorrent-endpoints). |
| `TORRENT_CLIENT_USERNAME` | **Yes** | Your torrent client username. |
| `TORRENT_CLIENT_PASSWORD` | **Yes** | Your torrent client password. |
| `TORRENT_CLIENT_CATEGORY` | No | (Optional) A default category to assign to downloads (e.g., `audiobooks`). |
| `QBITTORRENT_VERIFY_WEBUI_CERTIFICATE` | No | qBittorrent only. Defaults to `true`. Set to `false` if the qBittorrent WebUI uses HTTPS with a self-signed or otherwise untrusted certificate. |
| `QB_FORCE_START` | No | qBittorrent only. Set to `true` to force-start each torrent immediately after MouseSearch adds it. Defaults to `false`. |
| `RTORRENT_DIGEST_AUTH` | No | rTorrent only. Set to `true` to use HTTP Digest authentication instead of Basic auth. Required by some seedbox providers. Defaults to `false`. |

Client versions differ in a few ways that matter here:

- **Transmission** answers only host names on its `rpc-host-whitelist` (Transmission 2.94 enforces this even for a Docker container name). If MouseSearch reports "421 Misdirected Request", add the host name from `TORRENT_CLIENT_URL` to `rpc-host-whitelist` in Transmission's `settings.json`, or use Transmission's IP address. Transmission before 4.0 has no labels, so it offers no categories.
- **Deluge** needs its Label plugin for categories.

#### rTorrent / ruTorrent endpoints

MouseSearch talks to rTorrent over **XML-RPC**, so `TORRENT_CLIENT_URL` must point at an XML-RPC endpoint. Pointing it at the ruTorrent WebUI itself (e.g. `https://seedbox.example.com/rutorrent/`) will not work — that URL serves HTML, and MouseSearch will fail to parse the response.

Which endpoint to use depends on how your setup exposes rTorrent:

| Setup | `TORRENT_CLIENT_URL` |
| :--- | :--- |
| Self-hosted, XML-RPC proxied by Nginx/Apache (the usual `scgi_pass` / `mod_scgi` setup) | `http://<host>/RPC2` |
| Local rTorrent SCGI socket (`network.scgi.open_local = /path/to/rpc.sock` in `.rtorrent.rc`) | `scgi+unix:///path/to/rpc.sock` |
| Shared seedbox running ruTorrent, no direct XML-RPC exposed | `https://<seedbox address>/rutorrent/plugins/httprpc/action.php` |
| Some providers give each user a named path | `https://<seedbox address>/<username>/rutorrent/plugins/httprpc/action.php` |

Most shared seedbox providers do **not** expose a direct XML-RPC interface, so the ruTorrent `httprpc` plugin endpoint (`plugins/httprpc/action.php`) is typically the one that works. It is served by ruTorrent itself, which means it inherits ruTorrent's HTTP authentication — set `TORRENT_CLIENT_USERNAME` / `TORRENT_CLIENT_PASSWORD` to the same credentials you use to log into ruTorrent in a browser.

Notes:

- With a `scgi+unix://` URL, MouseSearch talks to rTorrent's native SCGI listener directly — no webserver involved. Username/password and `RTORRENT_DIGEST_AUTH` do not apply, and the MouseSearch process needs permission to traverse the socket directory and connect to the socket.
- When MouseSearch runs in Docker, mount the directory containing the socket into the container. Mounting the directory allows rTorrent to recreate the socket without leaving the container attached to a stale socket inode. For example:

  ```yaml
  services:
    mousesearch:
      volumes:
        - /path/on/host/rtorrent:/run/rtorrent
      environment:
        - TORRENT_CLIENT_TYPE=rtorrent
        - TORRENT_CLIENT_URL=scgi+unix:///run/rtorrent/rpc.sock
  ```

  Ensure the container user can traverse the mounted directory and connect to `rpc.sock`.
- If your provider's panel challenges you with HTTP Digest auth rather than Basic (common on seedboxes), also set `RTORRENT_DIGEST_AUTH=true`.
- The `httprpc` plugin must be enabled in ruTorrent. If it is not in your ruTorrent plugin list, ask your provider to enable it or check whether they document a dedicated XML-RPC URL.
- To confirm an endpoint before configuring MouseSearch:
  ```bash
  curl -u '<user>:<pass>' --data-binary \
    "<?xml version='1.0'?><methodCall><methodName>system.client_version</methodName><params></params></methodCall>" \
    -H 'Content-Type: text/xml' \
    'https://<seedbox address>/rutorrent/plugins/httprpc/action.php'
  ```
  A working endpoint returns an XML `<methodResponse>` containing your rTorrent version. HTML back means you have the wrong URL; a `401` means the credentials or auth scheme (see `RTORRENT_DIGEST_AUTH`) are wrong.

### Hardcover API permissions

MouseSearch uses a server-side Hardcover Personal Access Token (PAT). For the complete integration, including book enrichment and reading-status controls, grant these scopes:

* `read:catalog` — search and retrieve book, edition, author, and series metadata
* `read:me:content` — identify the signed-in Hardcover account without exposing email or role data
* `read:library` — display existing library and reading-status records
* `write:library` — add, update, and remove reading statuses

[Create a Hardcover PAT with the recommended MouseSearch scopes](https://hardcover.app/account/api/keys/new?scope=read%3Acatalog+read%3Ame%3Acontent+read%3Alibrary+write%3Alibrary).

For book enrichment only, the minimum required scope is `read:catalog:search`. Library status display and changes will remain unavailable without the additional account and library scopes. MouseSearch does not require the unrestricted `all` scope.

### Additional Configuration

| Variable | Required | Description |
| :--- | :--- | :--- |
| `DATA_PATH` | No | Directory path for storing app data files (config.json, database.json, ip_state.json). Defaults to `./data`. |
| `ENABLE_DYNAMIC_IP_UPDATE` | No | Set to `true` to enable automatic IP checking and updating of MAM's "Dynamic Seedbox IP" setting. Defaults to `false`. |
| `DYNAMIC_IP_CHECK_INTERVAL_SECONDS` | No | Number of seconds between host IP/ASN checks when automatic MAM updates are enabled. MouseSearch only calls MAM when a refresh is actually needed. Defaults to `300`. |
| `DYNAMIC_IP_STALE_RESPONSE_SECONDS` | No | Maximum age of the last successful MAM update response before MouseSearch refreshes it even if IP and ASN have not changed. Defaults to `86400`. |
| `DYNAMIC_IP_UPDATE_INTERVAL_HOURS` | Legacy fallback | Older hour-based interval. If `DYNAMIC_IP_CHECK_INTERVAL_SECONDS` is unset, MouseSearch converts this value to seconds for backward compatibility. |
| `AUTO_BUY_VIP` | No | Set to `true` to enable automatic VIP credit top-ups using bonus points. Defaults to `false`. |
| `AUTO_BUY_VIP_INTERVAL_HOURS` | No | Number of hours between automatic VIP purchases (only applies if `AUTO_BUY_VIP` is `true`). Defaults to `24`. |
| `AUTO_BUY_UPLOAD_ON_RATIO` | No | Set to `true` to enable automatic upload credit purchase when ratio falls below threshold. Defaults to `false`. |
| `AUTO_BUY_UPLOAD_RATIO_THRESHOLD` | No | If ratio falls below this value, automatically purchase upload credit. MAM requires minimum 1.0 ratio. Defaults to `1.5`. |
| `AUTO_BUY_UPLOAD_RATIO_AMOUNT` | No | Amount of upload credit (in GB) to purchase when ratio threshold is hit. Use whole numbers `>= 50`. Defaults to `50`. |
| `AUTO_BUY_UPLOAD_ON_BUFFER` | No | Set to `true` to enable automatic upload credit purchase when buffer is too low. Defaults to `false`. |
| `AUTO_BUY_UPLOAD_BUFFER_THRESHOLD` | No | If upload buffer (uploaded - downloaded) falls below this many GB, automatically purchase upload credit. Defaults to `10`. |
| `AUTO_BUY_UPLOAD_BUFFER_AMOUNT` | No | Amount of upload credit (in GB) to purchase when buffer threshold is hit. Use whole numbers `>= 50`. Defaults to `50`. |
| `AUTO_BUY_UPLOAD_ON_BONUS` | No | Set to `true` to enable automatic upload credit purchase when bonus points exceed a threshold. Defaults to `false`. |
| `AUTO_BUY_UPLOAD_BONUS_THRESHOLD` | No | If bonus points are at or above this value, auto-purchase upload credit until below threshold. Defaults to `5000`. |
| `AUTO_BUY_UPLOAD_BONUS_AMOUNT` | No | Amount of upload credit (in GB) to purchase per bonus-threshold check. Use whole numbers `>= 50`. Defaults to `50`. |
| `AUTO_BUY_UPLOAD_CHECK_INTERVAL_HOURS` | No | Number of hours between ratio/buffer/bonus checks (only applies if auto-buy upload is enabled). Defaults to `6`. |
| `AUTO_TASK_WEBHOOK_URL` | No | Optional webhook endpoint for auto-task notifications. When set, MouseSearch can notify on supported automatic task success/failure events. |
| `AUTO_TASK_WEBHOOK_EVENTS` | No | Optional event allowlist for webhook notifications. Accepts a JSON array or comma-separated list such as `["auto_buy_vip"]` or `auto_buy_vip,auto_buy_upload_bonus`. If unset, all supported auto-task webhook events are sent. |
| `AUTO_TASK_WEBHOOK_METHOD` | No | Webhook method: `POST` or `GET`. Defaults to `POST`. |
| `AUTO_TASK_WEBHOOK_PARAMS` | No | Optional query parameters for the webhook. Accepts either a JSON object or a query-string template such as `source=mousesearch&event={event}&status={status}`. |
| `AUTO_TASK_WEBHOOK_BODY` | No | Optional POST body template. Accepts JSON or raw text. Ignored for `GET` requests. |
| `BLOCK_DOWNLOAD_ON_LOW_BUFFER` | No | Set to `true` to prevent downloads when torrent size exceeds available buffer (prompts user to purchase upload credit). Defaults to `true`. |
| `AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD` | No | Set to `true` to auto-attempt spending a personal Freeleech wedge you already own before each download add. If the wedge cannot be applied, the torrent is still added. Defaults to `false`. |
| `AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_ENABLED` | No | Set to `true` to only auto-spend a personal Freeleech wedge when the torrent size is greater than the configured minimum. Defaults to `false`. |
| `AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB` | No | Minimum torrent size, in MB, required before auto-spending a personal Freeleech wedge when the minimum-size gate is enabled. Defaults to `0`. |
| `HAPTICS_ENABLED` | No | Set to `true` to enable frontend haptic feedback where the browser/device supports it. Defaults to `true`. |
| `AUTO_ORGANIZE_ON_ADD` | No | Set to `true` to enable auto-organization when torrents are added. Defaults to `false`. |
| `AUTO_ORGANIZE_ON_SCHEDULE` | No | Set to `true` to enable scheduled auto-organization. Defaults to `false`. |
| `AUTO_ORGANIZE_INTERVAL_HOURS` | No | Number of hours between scheduled organization scans (only applies if `AUTO_ORGANIZE_ON_SCHEDULE` is `true`). Defaults to `1`. |
| `AUTO_ORGANIZE_USE_COPY` | No | Set to `true` to copy files instead of hardlinking. Useful if download/organize paths are on different filesystems. Defaults to `false`. |
| `AUTO_ORGANIZE_SAVE_COVER` | No | Set to `true` to save each book's MyAnonaMouse cover as `cover.jpg` (or `.png`/`.webp`) in its organized folder. Never replaces an existing cover file. Defaults to `false`. |
| `DEFAULT_RELATIVE_PATH_TEMPLATE` | No | Default relative folder template used for organization paths. Supports `{Author}`, `{AuthorLastFirst}`, `{FirstAuthor}`, `{FirstAuthorLastFirst}`, `{Narrator}`, `{Series}`, `{SeriesNumber}`, `{Title}`, `{Category}`, `{Genre}`, `{Format}`, and `{Year}` tokens, plus optional text such as `{ - Series}` (see [Path Customization](#path-customization)). Leave it blank in the Settings UI for no subfolder. Defaults to `{Author}/{Title}`. |
| `ORGANIZED_PATH` | If auto-organization is enabled | The default *container* path for your organized library (e.g., `/downloads/organized/`). Additional destination paths can be configured from the Settings UI and assigned to media types. |
| `LOCAL_TORRENT_DOWNLOAD_PATH` | If auto-organization is enabled | The local path MouseSearch can access for completed torrent files (e.g., `/downloads/torrents/`). |
| `REMOTE_TORRENT_DOWNLOAD_PATH` | No | Optional remote/client-side view of that same download directory. Recommended when your torrent client runs in a different filesystem namespace, such as Docker vs bare metal. |
| `ENABLE_FILESYSTEM_THUMBNAIL_CACHE` | No | Set to `true` to enable filesystem caching of thumbnail images (stores in `DATA_PATH/cache/thumbnails`). Defaults to `true`. **Enable this if you experience slow thumbnail loading or suspect you're hitting MAM rate limits.** Cached thumbnails expire after 30 days. |
| `THUMBNAIL_CACHE_MAX_SIZE_MB` | No | Maximum cache size in megabytes (only applies when `ENABLE_FILESYSTEM_THUMBNAIL_CACHE` is enabled). Oldest files are deleted first when limit is exceeded. Defaults to `500`. |
| `MAX_SEARCH_RESULTS` | No | Maximum number of search results returned per query. Defaults to `50`. |
| `MAX_AUTOCOMPLETE_RESULTS` | No | Maximum number of autocomplete suggestions returned per query. Defaults to `20`. |
| `HARDCOVER_ENRICHMENT_ENABLED` | No | Enables server-side Hardcover enrichment for MAM search results. Defaults to `true`; requires `HARDCOVER_API_TOKEN`. |
| `HARDCOVER_API_TOKEN` | No | Hardcover GraphQL API token. Keep this server-side; it is never sent to browser code. Use the raw token; `Bearer ` is added automatically if omitted. |
| `HARDCOVER_API_URL` | No | Hardcover GraphQL endpoint. Defaults to `https://api.hardcover.app/v1/graphql`. |
| `HARDCOVER_USER_AGENT` | No | Descriptive User-Agent sent to Hardcover. Defaults to `MouseSearch Hardcover Enrichment`. |
| `HARDCOVER_RATE_LIMIT` | No | Shared global rate cap for all server-side Hardcover API requests, in requests per minute. Defaults to `60`; MouseSearch also honors the limits advertised in Hardcover's response headers. |
| `HARDCOVER_MATCH_THRESHOLD` | No | Fuzzy validation threshold on a 0-100 scale. Defaults to `78`. |
| `HARDCOVER_CONCURRENCY` | No | Maximum in-flight Hardcover enrichments. Defaults to `6`. |
| `HARDCOVER_SEARCH_PER_PAGE` | No | Hardcover candidates checked per search path. Defaults to `5`. |
| `RESULTS_DISPLAY_FIELDS` | No | List of fields to display in search results. Options: `date_uploaded`, `file_type`, `file_size`, `snatches`, `seeders`, `category`, `language`, `narrator`, `series`. |
| `RESULTS_SORT_MODE` | No | Initial search-results sort mode. The latest selection is persisted in `config.json`. Defaults to `quality_desc`. |
| `APP_LOG_LEVEL` | No | Application log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). Defaults to `INFO`. |
| `LOG_HTTP_REQUESTS` | No | Enables app-level HTTP request logging with sanitized query params. Defaults to `false`. |
| `LOG_HTTP_REQUESTS_INCLUDE_STATIC` | No | Includes `/static/*` and favicon requests in app-level request logs. Defaults to `false`. |
| `LOG_HTTP_REQUESTS_INCLUDE_EVENTS` | No | Includes `/events` (SSE) requests in app-level request logs. Defaults to `false`. |
| `ACCESS_LOGFILE` | No | Hypercorn raw access log destination (`/dev/null` disables, `-` logs to stdout). Defaults to `/dev/null`. |
| `PUID` | No | (Docker only) User ID to run the container as. Set to your host user's UID for correct file permissions. |
| `PGID` | No | (Docker only) Group ID to run the container as. Set to your host user's GID for correct file permissions. |

Legacy compatibility: `TORRENT_DOWNLOAD_PATH` is still accepted as an alias for `LOCAL_TORRENT_DOWNLOAD_PATH`, but new installs should use the new name.

### Auto-Task Webhook Templates

If `AUTO_TASK_WEBHOOK_URL` is set, MouseSearch sends webhook notifications for:

* `auto_buy_vip`
* `auto_buy_upload_ratio`
* `auto_buy_upload_buffer`
* `auto_buy_upload_bonus`
* `auto_update_ip`
* `auto_organize_on_download`
* `auto_organize_on_schedule`
* `watch_grabbed`
* `book_request` (someone requested a book; includes `{title}`, `{author}`, `{requested_by}`, `{media_type}` and `{note}`)
* `book_problem` (someone reported a problem with a book; `{reported_by}` instead of `{requested_by}`)
* `account_health` (a new problem with the MyAnonaMouse account: an unsatisfied torrent that isn't seeding or an unfinished one that stopped downloading, a torrent deleted from MyAnonaMouse still in the client, hit & run risks, the unsatisfied limit getting close, the ratio at or below 2.0 or 1.0, tracker errors or connectability; `{message}` lists them)

Set `AUTO_TASK_WEBHOOK_EVENTS` if you only want a subset of those events.

If you do not set `AUTO_TASK_WEBHOOK_PARAMS` or `AUTO_TASK_WEBHOOK_BODY`, MouseSearch sends a default structured payload:

* `GET`: default event fields are sent as query parameters.
* `POST`: default event fields are sent as a JSON body.

Templates may use placeholders such as `{event}`, `{task}`, `{status}`, `{success}`, `{timestamp}`, `{amount}`, `{seedbonus}`, `{error}`, `{reason}`, `{threshold}`, `{purchase_size}`, `{purchase_count}`, `{starting_seedbonus}`, and `{summary}`. Missing fields render as empty strings.

Example `POST` webhook:

```env
AUTO_TASK_WEBHOOK_URL=https://hooks.example.com/mousesearch
AUTO_TASK_WEBHOOK_EVENTS=["auto_buy_vip","auto_buy_upload_ratio","auto_buy_upload_buffer","auto_buy_upload_bonus","auto_update_ip","auto_organize_on_download","auto_organize_on_schedule"]
AUTO_TASK_WEBHOOK_METHOD=POST
AUTO_TASK_WEBHOOK_PARAMS={"source":"mousesearch","event":"{event}","status":"{status}"}
AUTO_TASK_WEBHOOK_BODY={"status":"{status}","summary":"{summary}"}
```

Example: new book requests and problem reports to [ntfy](https://ntfy.sh) (the message is the summary, e.g. `Task=Book request. Title=… Requested by=kid`):

```env
AUTO_TASK_WEBHOOK_URL=https://ntfy.sh/my-mousesearch-topic
AUTO_TASK_WEBHOOK_EVENTS=book_request,book_problem
AUTO_TASK_WEBHOOK_BODY={summary}
```

Example: [Gotify](https://gotify.net) (create an application in Gotify for its token):

```env
AUTO_TASK_WEBHOOK_URL=https://gotify.example.com/message
AUTO_TASK_WEBHOOK_PARAMS=token=YOUR_APP_TOKEN
AUTO_TASK_WEBHOOK_BODY={"title":"MouseSearch: {task}","message":"{summary}"}
```

Example `GET` webhook:

```env
AUTO_TASK_WEBHOOK_URL=https://hooks.example.com/mousesearch
AUTO_TASK_WEBHOOK_EVENTS=auto_buy_vip
AUTO_TASK_WEBHOOK_METHOD=GET
AUTO_TASK_WEBHOOK_PARAMS=source=mousesearch&event={event}&status={status}&summary={summary}
```

**About the `MAM_ID` session cookie:**

MouseSearch treats the configured `MAM_ID` as the starting cookie only. During normal API traffic it will use any newer `mam_id` returned by MAM and save that rotated value so restarts continue with the latest session cookie.

Because MAM rotates the `mam_id` on every request, give MouseSearch its own dedicated session (created on the [Security](https://www.myanonamouse.net/preferences/index.php?view=security) page) rather than sharing a session/cookie with another application — otherwise the two will invalidate each other's cookies and authentication will break intermittently.

If authentication fails because your server's public IP is not allowed for the session, MouseSearch surfaces the current public IP (with a copy button and a link to the security page) in **Settings → MyAnonaMouse Auth** so you can add it to the session's allowed IPs/ASNs.

**How to find your `MAM_ID`:**
1.  In any web browser, navigate to [Security](https://www.myanonamouse.net/preferences/index.php?view=security) on Myanonamouse
2.  Create a new session
    - IP address: run `curl icanhazip.com` from the server that will be hosting MouseSearch, and put output here
    - IP or ASN: `ASN` (ASN is more forgiving)
    - Dynamic Seedbox: choose `Yes` to allow MouseSearch to keep IP updated
    - Session Label: `MouseSearch`
3.  **IMPORTANT**: copy the `mam_id` value for configuring MouseSearch

### 4. Configure `compose.yaml`

Your `compose.yaml` file tells Docker how to run the app and, most importantly, where your files are. You **must** map your download and data directories.

Here is an example `compose.yaml`:

```yaml
# Copy this file to compose.yaml before running `docker compose up -d`.
services:
  mousesearch:
    image: sevenlayercookie/mousesearch:latest
    container_name: mousesearch
    restart: unless-stopped
    ports:
      - "5000:5000"
    volumes:
      - ./data:/data  # location that config, cache, and state files will be stored
      - /downloads:/downloads  # required if LOCAL_TORRENT_DOWNLOAD_PATH or ORGANIZED_PATH live under /downloads

      # If your torrent client reports a different in-container path, set
      # REMOTE_TORRENT_DOWNLOAD_PATH in .env to that client-visible path.

    env_file: .env  # optional: load environment variables from a file

    environment:
      - TZ=America/Chicago
      # Change these to match your host user (run 'id' in terminal to check)
      - PUID=${PUID:-1000}
      - PGID=${PGID:-1000}
```

**Note:** To build from source instead of using the pre-built image, replace `image: sevenlayercookie/mousesearch:latest` with `build: .` and ensure you've cloned the repository.

### 5. Run the Application

With your `.env` and `compose.yaml` files configured, start the application:

```bash
docker compose up -d
```

The application will be available at `http://<your-server-ip>:5000`.

## Usage

1.  Open the application in your browser.
2.  The app will show "NOT CONNECTED" for MAM and your torrent client.
3.  **Configure your settings:** You can configure all settings directly through the web interface, or use the `.env` file.
4.  Once configured, the dashboards should automatically update to "CONNECTED" and populate your user info.
4.  Use the search bar to find content.
5.  In the results, select a torrent category (if desired) and click "Download". A confirmation dialog will appear. If auto-organize is enabled, you can review/edit the relative organization path and choose a destination path before sending to your client.
6.  The torrent will be added, and a status badge will appear, polling your torrent client for live progress.

### Path Customization:
MouseSearch supports configurable default organization templates via Settings -> Directory Structure.

- **Template Editor**: Set `REL_PATH_TEMPLATE` from the UI using the tokens below, with quick-insert buttons and live preview.

| Token | Value | Example |
| --- | --- | --- |
| `{Author}` | Author name | `Frank Herbert` |
| `{AuthorLastFirst}` | Every author as Last, First, joined with ` & ` | `Preston, Douglas & Child, Lincoln` |
| `{FirstAuthor}` | Only the first listed author | `Frank Herbert` |
| `{FirstAuthorLastFirst}` | Only the first listed author, as Last, First | `Herbert, Frank` |
| `{Narrator}` | Narrator names, joined with commas (blank when unavailable) | `Stephen Fry` |
| `{Series}` | Series name, with HTML entities decoded before filename sanitization (blank if the torrent has no series) | `Dune` |
| `{SeriesNumber}` | Position within the series | `1` |
| `{SeriesNumber:02}` | Series position with a minimum two-digit integer part (use `:03` for three digits; widths 1–10 supported) | `01`, `23`, `01.5` |
| `{Title}` | Torrent title | `Dune` |
| `{Category}` | Media type from the MAM category | `Audiobooks`, `Ebooks` |
| `{Genre}` | MAM subcategory | `Science Fiction` |
| `{Format}` | File format, uppercased | `M4B`, `EPUB MOBI` |
| `{Year}` | Publication year from the torrent's Hardcover book match (blank when Hardcover enrichment is off or found no book) | `1965` |

  Tokens that have no value collapse out of the path rather than leaving an empty folder level, so `{Author}/{Series}/{Title}` yields `Frank Herbert/Dune` for a standalone book. To reproduce a `Audiobooks/Science Fiction/Frank Herbert/Dune` layout, use `{Category}/{Genre}/{Author}/{Title}`.

  **No subfolder:** leave the template blank to put each torrent's files (and any folders inside it) straight into the destination folder, for example a Calibre auto-add folder. It works for the global template, for one media type (switch on that type's custom template and leave it empty, e.g. e-books flat while audiobooks keep their folders), or for a single download in the Confirm Download dialog. A media type whose template switch is off uses the global template. **Save Cover Image** is skipped for these, since every book would share one `cover.jpg`. If a book's file has the same name as a different file already in the folder (two audiobooks that both have `01.mp3`, say), MouseSearch links none of that book's files, overwrites nothing, and leaves it pending with a warning, so books are never mixed together.

  Before this, a blank template meant `{Author}/{Title}`. On first start, MouseSearch sets a blank default template to `{Author}/{Title}` and turns off blank media-type templates once, so existing setups keep organizing exactly as before.

  **Series-number padding:** `{SeriesNumber}` stays unpadded. Use `{SeriesNumber:02}` or an optional group like `{ #SeriesNumber:02}` to add leading zeros. Fractional positions keep their fraction (`1.5` → `01.5`), larger positions are never truncated, and absent numbers stay blank. Non-numeric positions are left unchanged. This changes new organization paths; existing folders are not renamed.

  **Optional text:** put fixed text inside the braces, next to the token name, to include it only when that token has a value. `{prefix Token suffix}` renders as `prefix + value + suffix`, or nothing at all when the token is empty. For example, `{Author}/{Title}{ - Series}{ #SeriesNumber}{ (Year)}` yields:

  | Book | Result |
  | --- | --- |
  | In a series, year known | `Brandon Sanderson/Oathbringer - The Stormlight Archive #3 (2017)` |
  | Standalone, year known | `Andy Weir/Project Hail Mary (2021)` |
  | Standalone, no year | `Andy Weir/Project Hail Mary` |

  **Last, First names:** the surname is the last word of the name, with particles such as `van`, `de` or `Le` kept with it and suffixes kept at the end, so `Ursula K. Le Guin` becomes `Le Guin, Ursula K.` and `Kurt Vonnegut Jr.` becomes `Vonnegut, Kurt, Jr.`. Single-word names (`Plato`) are left as they are. Use `{FirstAuthor}` or `{FirstAuthorLastFirst}` to keep co-written books in the first author's folder.

  The text may include `/`, so `{Author}/{Series/}{Title}` adds a series folder only for books in a series. Leading and trailing spaces are trimmed from each folder name.
- **Environment Default**: Set `DEFAULT_RELATIVE_PATH_TEMPLATE` in `.env` to control the default template used by the app.
- **Per-Download Tag Builder**: When `AUTO_ORGANIZE_ON_ADD` is enabled, the download confirmation modal shows the same tag builder as Settings, seeded with your configured template and this torrent's values:
  - **Path Template** — the template for this one download. Tag buttons add a token, or remove it if it is already present; a tag with no value for this torrent (no series, no genre) is greyed out. The reset button restores your configured default.
  - **Relative Path** — the resolved path, freely editable for a one-off override. Changing the template rebuilds it.
  - Neither field affects your saved default; edits apply only to the download being confirmed.
- **Destination Selection**: In Settings → Auto-Organize, set a **Default Organized Destination Path** and optionally add extra destination paths that can be assigned as defaults per media type (Audiobooks, E-Books, Musicology, Radio).
- **Category-Based Destination Defaults**: In the download confirmation modal, the destination dropdown is auto-selected from your configured media-type destination when available; otherwise it falls back to the default organized destination path.
- **Download-Only Confirm**: When `AUTO_ORGANIZE_ON_ADD` is disabled, the same modal is used as a lightweight confirmation without path editing.

## [BETA] Auto-Organization Feature

This feature is designed to automate your media library. When enabled, it hard-links (default) or copies completed audio files from your "messy" download directory into a "clean" library directory, organized in subdirectories by `Author/Title` or `Author/Series/Title`.

It **defaults to hard links**, which means it takes up **no additional disk space**, and **it will not interfere with torrent seeding**.

### Configuration Options

You can control two separate aspects of auto-organization:

- **`AUTO_ORGANIZE_ON_ADD`**: Automatically organize files when torrents are added to your torrent client via the MouseSearch interface.
- **`AUTO_ORGANIZE_ON_SCHEDULE`**: Periodically check for unorganized files at a configurable interval (mainly used as a backup to the ON_ADD functionality).
- **`AUTO_ORGANIZE_INTERVAL_HOURS`**: How often (in hours) to run the scheduled organization scan (defaults to 1 hour).
- **`AUTO_ORGANIZE_USE_COPY`**: If set to true, MouseSearch will copy files instead of hardlinking them. Enable this if your downloads and organized library reside on different filesystems/disks.
- **`AUTO_ORGANIZE_SAVE_COVER`** ("Save Cover Image" in the UI): Saves the book's MyAnonaMouse cover as `cover.jpg` (or `.png`/`.webp`) in each organized book's folder, for apps like Audiobookshelf. An existing cover file is never replaced.
- **Default Organized Destination Path (UI)**: Base destination path used for organization and as a fallback when no media-type mapping is configured.
- **Additional Destination Paths (UI)**: Optional extra destination roots; each can be marked as the default for one media type.

### How It Works

1.  When `AUTO_ORGANIZE_ON_ADD` is enabled and you add a torrent, MouseSearch calculates its infohash and saves the Author/Title metadata from Myanonamouse to `./data/database.json`.
2.  When `AUTO_ORGANIZE_ON_SCHEDULE` is enabled, the app includes a scheduler that runs at the configured interval (default: every hour, configurable via `AUTO_ORGANIZE_INTERVAL_HOURS`) to check for unorganized files.
3.  Both methods check `database.json` for any torrents downloaded via MouseSearch that are currently unorganized.
4.  For each unorganized torrent, MouseSearch talks with your torrent client to figure out where the torrent files currently are, then hardlinks (or copies) them to your `organized` directory.

> **Note:** currently MouseSearch only organizes torrents that have been downloaded using MouseSearch **after** this feature has been enabled. May in the future make this more flexible.

### Critical Setup Requirement

**If using the default Hardlink mode (`AUTO_ORGANIZE_USE_COPY=false`):**

Your source (`LOCAL_TORRENT_DOWNLOAD_PATH`) and destination directories (`ORGANIZED_PATH` and/or any additional destination paths) **must**:
1. exist on the same filesystem
2. **AND** within the same volume mount (if using Docker)

**If using Copy mode (`AUTO_ORGANIZE_USE_COPY=true`):**

You may use different filesystems or Docker volumes, but be aware that this will double the disk usage for every downloaded file.

#### Recommended File Structure (for Hardlink mode)

       downloads
       ├── organized <- where your organized files will appear (point Audiobookshelf here)
       └── torrents <- where your torrent client downloads files to

**Correct `.env` and Host Path Example:**

* **Host Path:** `/mnt/storage/downloads`
* **Volume Mount (Docker):** `- /mnt/storage/downloads:/downloads`
* **.env `LOCAL_TORRENT_DOWNLOAD_PATH`:** `/downloads/torrents/`
* **.env `ORGANIZED_PATH`:** `/downloads/organized/`

If your torrent client reports a different path than MouseSearch can access locally, also set `REMOTE_TORRENT_DOWNLOAD_PATH`. Example: `REMOTE_TORRENT_DOWNLOAD_PATH=/data/torrents` and `LOCAL_TORRENT_DOWNLOAD_PATH=/downloads/torrents`.

This setup guarantees that both paths point to the same underlying device, allowing hard links to be created.

---

## [BETA] Watches

Watches are saved MAM searches (an author, a series, a keyword) that MouseSearch checks on a schedule, sending new matches to your torrent client. Turn them on in **Settings → Watches**, reload the page, then use the **Watches** button under the search box.

Watches are built to protect your account first:

- **A new watch never grabs the back-catalog.** Its first run only records what already exists; only releases uploaded after that are grabbed. Changing a watch's search re-baselines it. Tick *Also grab matches that already exist* to opt out.
- **Each watch has a cost policy.** It can take only freeleech torrents (the default), freeleech or a wedge, or freeleech, a wedge or ratio.
- **Limits apply across all watches:** a number of unsatisfied-torrent slots that are always kept free, a maximum number of grabs per 24 hours, and a ratio floor for grabs that cost ratio. These are checked against live MAM stats before each run. If the stats can't be read, nothing is grabbed.
- **Wedges are opt-in.** Watches spend Freeleech wedges only when *Allow watches to spend Freeleech wedges* is on, and always keep the reserve you set. Wedges are never bought, and watches never spend bonus points. Your global *Auto-Use Freeleech Wedge on Download* setting does not apply to watch grabs.
- **Nothing is grabbed twice.** Torrents you've already snatched on MAM, already have in your client, or that another watch grabbed are skipped.
- **Retries happen automatically.** Matches that can't be grabbed yet (per-run cap, limits, not free) are retried on later runs. If MAM refuses a request (auth, blocked, rate limited), the whole run stops.
- **Preview** shows what a run would do without grabbing anything, and **History** lists each watch's grabs and errors. Grabs send the `watch_grabbed` webhook event.

**Users' own watches.** With sign-in on, users can create up to 10 watches of their own (turn this off with *Let users create their own watches*). They see and change only theirs; administrators see everyone's, with the owner's name. A user's watch downloads new freeleech matches their account may download, to the locations set for them and within the same limits; everything else becomes a book request for you to approve (requests don't count toward the daily grab limit, but do count toward the watch's per-run limit). Their watches never spend wedges or ratio, skip books their content limits hide, and stop if their account is disabled or deleted. They hear about matches in MouseSearch and through their personal notifications.

Watch data is stored in `DATA_PATH/watches.db`. The settings can also be set as environment variables: `WATCHES_ENABLED`, `WATCHES_ALLOW_WEDGES`, `WATCHES_ALLOW_USERS` (default `true`), `WATCHES_WEDGE_RESERVE` (default `5`), `WATCHES_UNSAT_RESERVE` (default `10`), `WATCHES_MIN_RATIO` (default `2.0`), `WATCHES_DAILY_GRAB_LIMIT` (default `10`).

---

## Users, Sign-in & Book Requests

Sign-in is **off by default**: MouseSearch works exactly as before, with everyone who can reach it acting as the administrator. Turn it on when you want password protection, or when you share MouseSearch with a household.

### Turning sign-in on

Open **Settings → Users**, switch on **Require sign-in**, enter the administrator username and password you'll use, and save. That account is created (or checked, if it already exists) and your browser is signed in as it, so you can't lock yourself out by turning sign-in on.

For Docker you can also set `AUTH_ENABLED=true` plus `AUTH_ADMIN_USERNAME` / `AUTH_ADMIN_PASSWORD`; the administrator is created on first start while there are no accounts yet. If sign-in is on and no account exists, the sign-in page asks you to create the administrator.

### Account types

Each account has a role and, for users, a download setting. Everyone shares the one configured MAM account and torrent client.

| Account | Can do |
| --- | --- |
| Administrator | Everything: settings, users, approvals, the MAM account panel, bonus-point purchases, everyone's watches |
| User: *download anything* | Search and download directly |
| User: *freeleech only* | Download freeleech torrents directly; request anything else |
| User: *request everything* | Search and send requests |

Non-administrators never see settings or stored credentials. When a user downloads, MouseSearch takes the download link and freeleech status from its own MAM results rather than from the browser, ignores custom destination paths, and never spends a wedge unless the account is set to *download anything*. MAM cookies are only ever sent to MAM.

MAM download links work without signing in to MAM, so search results only include them for torrents the viewer may download directly. Everyone else sees **Request**, and **Save .torrent** in the book details is disabled.

Only administrators choose where downloads go. Users and guests don't see the category picker or the path fields: their direct downloads use the default category for the book's type and your configured destination and path template, and for requests you pick the category and path when approving. To send one person's books somewhere else (say, a child's own Audiobookshelf library), open their account under **Settings → Users** and set **Where their downloads go**: a torrent-client category and destination for each type of book. Their direct downloads use it, and approving their requests starts from it.

**Request and download limits** (Settings → Users → *Limits for users*) cap how much each user can request and download in a rolling day, week or month: a number of requests, a number of downloads, and gigabytes downloaded. Leave any of them blank for no limit. You can give someone their own limits in their account instead. Administrators have no limits. Requests they cancel give the slot back, and requests you approve don't count toward their downloads, so someone over their download limit is offered a request instead. Their watches follow the same rules: over the download limit, a match becomes a request, and over the request limit it waits for the next run. Each person sees what they've used at the top of **My downloads**.

**Content limits** in the same place hide books from one person: choose MyAnonaMouse content flags (crude language, violence, some or explicit sexual content) and categories. MouseSearch asks MAM to leave flagged books out of their searches, drops anything in a hidden category, refuses those books if they try to download or request them anyway, and turns off search suggestions for them. Flags are only as good as uploaders' tagging.

### Profiles and preferences

With sign-in on, everyone's display choices are their own and follow them to any device: sort order, the details shown on result cards, default search filters, light/dark theme and haptics. **Profile & preferences** in the account menu sets a display name, a profile picture (shown on the account menu; cropped to a square and shrunk in the browser before upload, which also drops photo metadata such as location) and the theme and haptics. Administrators see everyone's pictures in **Settings → Users** and can remove them.

**Download history:** **My downloads** in the account menu lists everything downloaded for you, with its status in the torrent client: your own downloads, your approved requests and what your watches downloaded. Administrators see **Download history** for everyone (or one person) and can remove entries; removing one doesn't touch the torrent.

**Notifications:** each person can connect their own [ntfy](https://ntfy.sh) topic, Gotify server or webhook (JSON: `event`, `title`, `message`, `details`) and pick what they hear about: decisions on their requests and problem reports, their downloads (including approved requests) finishing, and their watches finding books. **Send a test** checks it. MouseSearch only sends its own fixed text to that address; administrators can also choose *New requests and problem reports waiting for me*. New requests are also sent to the [automatic-task webhook](#auto-task-webhook-templates).

New users, guests and anyone who hasn't chosen yet get the shared defaults. An administrator sets those with **Make my choices the default for everyone** in their own Profile. While sign-in is off there's only the shared setting, as before.

### Guest access

**Settings → Users → Guest access** lets people who aren't signed in search and read book details, with no account. It's off by default and only available while sign-in is on. Guests never see settings, account pages or other people's requests; they get a **Sign in** button instead.

Guests act through your MyAnonaMouse account, so only turn this on for a private network or behind a reverse proxy that limits who gets in. Each permission is a separate switch, off by default, and MouseSearch asks you to confirm before turning one on:

- **Guest searches per hour** (default 30), shared by all guests together. Guests don't get search suggestions as they type, since each would be a MyAnonaMouse request.
- **Show guests which books are already downloaded**, and the torrent client's status. Off by default, so guests don't see what you've downloaded.
- **Let guests request books**, with **guest requests per hour** (default 10). Guest requests wait in **Book requests** under the name `guest`, like anyone else's. The request form asks guests for their name in the note. Guests aren't told when a request is approved, and can't cancel requests or report problems.
- **Let guests download**, **freeleech books only** (recommended) or any book, with **guest downloads per hour** (default 5). Guest downloads go to the default category for the book's type, and guests never spend personal freeleech wedges. With freeleech only, other books offer a request (if guest requests are on) or **Sign in**.

Every limit is shared by all guests together, `0` means no limit, and the counts reset when MouseSearch restarts.

### Book requests

Users who can't download a torrent directly see **Request** instead of **Download**. Requests (with an optional note) appear under **Book requests** for administrators, with a badge for pending ones, and can be filtered by type (audiobooks, e-books, …). Click a request's title to open the book's details. Pick the torrent-client category to download it to (it starts at the default for that type of book), then **Approve** opens the usual Confirm Download dialog for the requested book (destination, path template and relative path, and the freeleech wedge button); confirming it approves the request and sends the torrent to the client. **Approve with wedge** opens the same dialog with a freeleech wedge already chosen. To get new requests on your phone (ntfy, Gotify or any webhook), see [Auto-Task Webhook Templates](#auto-task-webhook-templates): requests send the `book_request` event. Requesters are notified live when their request is approved or declined, and **My requests** shows the download's progress. Downloads record who requested and approved them in `database.json`.

### Reporting a problem with a book

**Account health (administrators):** the MyAnonaMouse panel on the main page shows your account at a glance. It shows how many torrents are seeding, downloading or not seeding, satisfied or not, with their sizes, and your unsatisfied torrents against your limit. A collapsible list shows each unsatisfied torrent with MyAnonaMouse's own seeding time, the date to seed it by, who MouseSearch downloaded it for, and whether your torrent client is seeding, has paused it or no longer has it. Warnings appear for unsatisfied torrents that aren't seeding (hit & run risk) or unfinished downloads holding an unsatisfied slot, and can be dismissed one at a time. Torrents MyAnonaMouse deleted that are still in your torrent client (its tracker says they're no longer registered) are listed apart, with buttons to remove each from the client, with or without deleting its files, and a link to acknowledge them on MyAnonaMouse. With rTorrent, MouseSearch has rTorrent delete the files itself (rTorrent's own `execute` command runs `rm` on the files the torrent lists, then removes the folders they leave empty), so this needs an rTorrent that's allowed to run commands; if it isn't, nothing is removed and the panel says so. Warnings also appear when you're close to the unsatisfied limit, for tracker messages about any torrent in your client, for tracker errors and if MAM can't connect to your client. It also lists the clients MAM sees, and your recent wedges and gifts, marking wedges MouseSearch spent and who the download was for. MouseSearch checks when you open the panel, at most every 5 minutes (the refresh button: once a minute).

**Books that aren't on MyAnonaMouse yet.** Signed-in people can ask for a book MAM doesn't have: **Ask for a book that isn't on MyAnonaMouse** in the requests panel, or **Not on MyAnonaMouse? Ask for it** when a search finds nothing. They find the book on Hardcover (or type the title and author) and choose audiobook, e-book or either. MouseSearch looks for it on MAM right away and then every few hours. When a torrent with the same title (ignoring subtitles) and one of the authors shows up, the request turns into an ordinary request for that torrent, preferring the chosen format, freeleech, then the best-seeded copy. You and the requester are told, and you approve it as usual. Until then you can **Check MyAnonaMouse now**, **Search** for it yourself, **Close** it (for example, if you got it elsewhere) or **Decline** it. These count toward the person's request limit.

If a downloaded book is wrong (the wrong edition, missing chapters, poor audio), anyone who can request books can say so: **Report a problem** in the book's details, or on an approved request under **My requests**. Reports appear in the administrator's **Book requests** list with a red flag. **Mark resolved** closes one, with an optional reply that the reporter sees. Reports also send the `book_problem` webhook event.

### Passkeys

Anyone can add a passkey from **Sign-in & security** in the account menu, then sign in with their fingerprint, face or device PIN. The sign-in page also offers saved passkeys straight from the username field. Passkeys are on by default once sign-in is on (**Settings → Users → Allow passkeys**).

Browsers only allow passkeys over **HTTPS** (or on `localhost`), and a passkey belongs to the address it was created on. If people reach MouseSearch at more than one address, set **MouseSearch address** in **Settings → Users** (`AUTH_PUBLIC_URL`, e.g. `https://books.example.com`) and always use that one.

### Sign in with Google, Apple, Microsoft, Facebook, GitHub, …

Under **Settings → Users → Sign-in providers**, add as many providers as you like. Each one shows the **redirect URI** to register with the provider.

| Type | What you need |
| --- | --- |
| Google | An OAuth client ID ("Web application") from Google Cloud Console → APIs & Services → Credentials |
| Microsoft | An app registration in Microsoft Entra ID with a Web redirect URI and a client secret; pick the tenant (`common` for any account) |
| Apple | An Apple Developer account: a Services ID (the client ID), a Sign in with Apple key (`.p8`), its Key ID and your Team ID. MouseSearch signs Apple's short-lived client secret with that key for you. Apple only redirects to HTTPS addresses on a real domain. |
| Facebook | An app at developers.facebook.com with Facebook Login and the redirect URI under *Valid OAuth Redirect URIs* |
| GitHub | An OAuth App under Settings → Developer settings |
| OpenID Connect | Any provider with OpenID Connect discovery (Authentik, Keycloak, Authelia, GitLab, Zitadel, …): its issuer URL, client ID and secret |
| OAuth 2 | Anything else: authorization, token and user-info URLs, and which user-info fields hold the id, email and name |

People link a provider to their account from **Sign-in & security**, after which it signs them in. By default nobody gets a new account just by signing in with Google: an administrator can turn on **Create accounts for new people automatically** per provider, and it then only applies to *verified* email addresses on that provider's allowlist (exact addresses, `@yourdomain.com`, or `*` for anyone). New accounts are users with the default download setting.

OpenID Connect ID tokens are verified (signature, issuer, audience, expiry and nonce) and PKCE is used wherever the provider supports it. A sign-in can only finish in the browser that started it.

### Sign-in links

**Invitations:** **Invite someone** under Settings → Users makes a link that lets people create their own account: they choose a username and password, or join with one of your sign-in providers (even one without automatic accounts). You choose what their account can do, how long the link works (a day, a week or a month) and how many people can use it (up to 25). Invitations only ever create user accounts, never administrators. The link is shown once. The list under the button shows who joined, and **Withdraw** stops a link from working.

In the user editor, **Create sign-in link** makes a link that signs that person in once, within 3 days. Use it to onboard someone without a password (they then add a passkey or link Google from **Sign-in & security**) or to let someone back in who lost their password. Users can be created without a password for this.

Nobody can remove their last way to sign in.

### Hardcover accounts

Everyone can link their own Hardcover account from the account menu (**Hardcover account**) with their API token from [hardcover.app/account/api](https://hardcover.app/account/api). Their reading statuses then show on search results, and status changes go to their own library.

Administrators can also link, replace or unlink anyone's Hardcover token from the user editor in **Settings → Users**; tokens are checked with Hardcover before they're saved and are never shown again.

Without a link, administrators keep using the token from **Settings → Hardcover**, as before. Other accounts still get book information from that token, but its owner's reading statuses are hidden from them. Enrichment results for a search only go to the person who searched.

### Reverse proxy sign-in (Authelia, Authentik, oauth2-proxy, …)

If a reverse proxy already signs people in, MouseSearch can trust the username header it sends. In **Settings → Users → Reverse proxy sign-in**, turn it on, set the header (default `Remote-User`) and list the proxy's address under **Trusted proxy addresses** (an IP or CIDR range, e.g. `172.18.0.0/16` for a Docker network). Headers from any other address are ignored, so nobody can sign in by sending the header themselves.

A proxy username signs into the MouseSearch account with the same name, or one you've linked to it in the user editor. Optionally, accounts can be created automatically on first sign-in with the default download setting. The proxy only says *who* someone is; their role and download setting still come from MouseSearch. Password sign-in keeps working alongside it.

### Torrent-client webhooks

With sign-in on, calls to `/organize` (for example a torrent client's "run on completion" command) need the token shown under **Settings → Users → Webhooks**:

```
curl -X POST "http://mousesearch:5000/organize/%I?token=<token>"
```

The token can also be sent as an `X-MouseSearch-Token` header.

### Locked out?

Run these where MouseSearch's data lives (in Docker, `docker exec -it mousesearch python -m accounts …`):

```bash
python -m accounts list                     # list accounts
python -m accounts reset-password admin     # set a new password (also re-enables the account)
python -m accounts create-admin newadmin    # add another administrator
python -m accounts disable-auth             # turn sign-in off, then restart MouseSearch
```

### Security notes

- Passwords are hashed with scrypt; sign-in sessions are stored server-side and can be signed out per user. Changing a password or disabling an account signs it out everywhere.
- Repeated failed sign-ins are throttled per address and per username.
- The session cookie is `HttpOnly` and `SameSite=Lax` (and `Secure` over HTTPS), and state-changing requests must come from MouseSearch's own address. Behind a proxy that rewrites the `Host` header, forward `X-Forwarded-Host` or list your address under **Extra trusted addresses** (`AUTH_TRUSTED_ORIGINS`).
- Accounts, passkeys and linked sign-ins live in `DATA_PATH/users.db`; sign-in provider settings (including their client secrets) are in `config.json`.

Sign-in settings can also be set as environment variables (values saved from the UI take precedence): `AUTH_ENABLED`, `AUTH_PUBLIC_URL`, `AUTH_PASSKEYS_ENABLED` (default `true`), `AUTH_GUEST_ENABLED` (default `false`), `AUTH_GUEST_SEARCHES_PER_HOUR` (default `30`, `0` for no limit), `AUTH_GUEST_SHOW_STATUS` (default `false`), `AUTH_GUEST_ALLOW_REQUESTS` (default `false`), `AUTH_GUEST_REQUESTS_PER_HOUR` (default `10`), `AUTH_GUEST_DOWNLOAD_POLICY` (blank for none, `freeleech` or `unrestricted`; default blank), `AUTH_GUEST_DOWNLOADS_PER_HOUR` (default `5`), `AUTH_USER_LIMITS` (JSON such as `{"days": 7, "requests": 5, "downloads": 3, "gigabytes": 20}`; default none), `AUTH_SESSION_DAYS` (default `30`), `AUTH_DEFAULT_DOWNLOAD_POLICY` (`unrestricted`, `freeleech` or `approval`; default `approval`), `AUTH_PROXY_ENABLED`, `AUTH_PROXY_HEADER`, `AUTH_PROXY_TRUSTED_NETWORKS`, `AUTH_PROXY_AUTO_CREATE`, `AUTH_PROXY_LOGOUT_URL`, `AUTH_TRUSTED_ORIGINS`.

---

## Feature Roadmap

Planned features and enhancements for future releases:

#### Enhanced Organization
- [ ] **LLM-Powered Auto-Organization**: Leverage large language models to intelligently organize media with improved accuracy for:
  - Better author/title extraction and normalization
  - Series detection and ordering
  - Handling edge cases and non-standard naming conventions
  - Smart metadata enrichment
- [ ] **Organize Existing Library**: MouseSearch currently only organizes new books added via MouseSearch. May expand this to existing books later.

#### Torrent Client Support
- [x] **qBittorrent** support
- [x] **Transmission** support
- [x] **Deluge** support
- [x] **rTorrent** support

**Have a feature request?** Open an issue on [GitHub](https://github.com/sevenlayercookie/MouseSearch/issues) to suggest new features
