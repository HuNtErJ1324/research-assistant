# Deploy: always on, from your other devices

How to keep Research Assist running and open it from your phone and other computers, and how to back it up.

By default only the computer that runs Research Assist can open it. Pick one way to open it to your other
devices; `RA_AUTH` decides who gets in, and the Host, cross-site and framing checks apply in every mode.

| `RA_AUTH` | Who gets in | Use it for |
|---|---|---|
| `local` | requests from this machine only | the default for `up` and `serve` |
| `token` | anyone with the access token (a sign-in link sets a cookie; agents send `Authorization: Bearer`) | your home network |
| `tailscale` | your Tailscale login (and logins listed in Settings → Access), through `tailscale serve` | your devices anywhere, over your tailnet |
| `none` | anyone who can connect | Docker, where the port is published on 127.0.0.1 only; refused on other binds |

**Linux server with systemd**, optionally published to your tailnet:

```bash
deploy/install.sh                  # build and install a systemd user service on 127.0.0.1:8484
deploy/install.sh --tailscale      # ... and publish it with `tailscale serve` (HTTPS, tailnet only, RA_AUTH=tailscale)
journalctl --user -u research-assist -f        # logs
```

Then open `https://<host>.<tailnet>.ts.net:8484` on your other devices. On a phone, *Add to Home Screen*
installs it as an app.

**Your home network with an access token**: in `.env` set `RA_AUTH=token`, `RA_HOST=0.0.0.0` and
`RA_PUBLIC_URL=http://<this computer's address or name>:8484` (the server answers only to the names it
knows), start it, and run `uv run --project backend research-assist token` to print the sign-in link. Open
it once on each device. With Docker, put `RA_AUTH=token` and `RA_PUBLIC_URL` in `docker.env` and publish the
port on all interfaces in a `compose.override.yaml`:

```yaml
services:
  research-assist:
    ports: !override
      - "8484:8484"
```

and get the link with `docker compose exec research-assist research-assist token`.

## Back up

Back up the data folder (or the Docker volume) while the server is stopped, or
`sqlite3 data/research-assist.db ".backup backup.db"` while it runs.
