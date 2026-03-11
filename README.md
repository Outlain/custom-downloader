# Custom Downloader

A lightweight web-based downloader powered by FastAPI and aria2.

## Features

- Simple desktop/mobile-friendly web UI
- Download directly from a URL
- Optional filename override
- Preserve original file extension
- Supports custom headers, cookies, referer, and user-agent
- Downloads into an incomplete folder first
- Moves completed downloads into a complete folder
- Cancels clean up staged partial files
- Live progress updates without refreshing the form
- Download history stored in SQLite

## Warning

This project can run with built-in Basic Auth, but auth is still optional unless you set credentials.

Use it only on:
- a trusted LAN
- behind a VPN like Tailscale
- or behind a reverse proxy with auth

Do **not** expose it directly to the public internet without adding authentication.

By default, the app also blocks download targets on private/local networks. Set `ALLOW_PRIVATE_NETWORK_DOWNLOADS=true` only if you intentionally want LAN/internal downloads.

## Docker

### Run with Docker Compose

Copy `docker-compose.example.yml` to `docker-compose.yml`, then update the image path if needed.

`APP_PORT` now controls both the app's internal listening port and the example compose port mapping.

```bash
docker compose up -d
```

### Volumes

- `./data` → SQLite database and app data
- `./downloads` → parent download mount containing:
- `./downloads/incomplete` → temporary download staging
- `./downloads/complete` → completed downloads

## Environment Variables

- `TZ` - timezone
- `APP_PORT` - app port inside the container and default compose port mapping
- `DATA_DIR` - internal data path
- `INCOMPLETE_DIR` - internal incomplete path
- `COMPLETE_DIR` - internal complete path
- `AUTH_USERNAME` - enables built-in Basic Auth when set together with `AUTH_PASSWORD`
- `AUTH_PASSWORD` - enables built-in Basic Auth when set together with `AUTH_USERNAME`
- `ALLOW_PRIVATE_NETWORK_DOWNLOADS` - set to `true` to permit LAN/private-IP download targets

`AUTH_USERNAME` and `AUTH_PASSWORD` must either both be set or both be left empty.

## GitHub Container Registry

The GitHub Actions workflow publishes the image to:

`ghcr.io/<repo-owner>/custom-downloader:latest`

## Notes

If you want to run this through Gluetun or another VPN container, you can adapt your compose setup to use a shared network namespace, for example with:

```yaml
network_mode: "container:gluetun"
```

and expose the port on the VPN container instead.
