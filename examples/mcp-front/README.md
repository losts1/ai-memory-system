# Deploying the MCP front door

The instance is a pure front door: TLS, OAuth, and a reverse proxy into a reverse SSH
tunnel. It holds **no** `.env.neo4j`, no Bolt, no Ollama, no memory. A compromised instance
can call the five MCP tools and nothing else — it cannot run Cypher. Of those five, only
`write` is rate limited and prompt-guard scanned; `search`, `traverse`, `stats` and
`health` are neither, here or at home (`docs/MCP-SECURITY.md` §4.1).

## 1. Instance

Ubuntu, Python 3.12, a `t3.micro` is enough.

```bash
sudo useradd --system --home /var/lib/ai-memory --shell /usr/sbin/nologin ai-memory
sudo install -d -o ai-memory -g ai-memory -m 0700 /var/lib/ai-memory
sudo apt-get install -y python3-venv
sudo python3 -m venv /opt/ai-memory/venv
# The wheel is built on the home box and copied over -- see the note directly below.
sudo /opt/ai-memory/venv/bin/pip install '/tmp/ai_memory_system-1.4.0-py3-none-any.whl[mcp-front]'
```

**Install from a locally built wheel, not from an index.** `pip install
'ai-memory-system[mcp-front]'` — which this section used to say — cannot work. The
distribution has never been published to PyPI (`pypi.org/pypi/ai-memory-system` returns
`404`), and `ai_memory_front/` is not in the public repository at all: it is private-only
after v1.4.0, so even a source install from `origin/master` would silently lack the very
package this section is installing. Build the wheel on a box that has the private checkout,
then copy it across:

```bash
# on the home box, from the repo root
venv/bin/pip wheel --no-deps -w /tmp/dist .      # NOT --no-build-isolation unless that
                                                 # venv has setuptools, else the build
                                                 # fails: Cannot import setuptools.build_meta
scp /tmp/dist/ai_memory_system-*.whl <instance>:/tmp/
```

Confirm the wheel actually contains the front door before shipping it — a packaging config
that misses `ai_memory_front*` produces a wheel that installs cleanly and then has no
`ai-memory-mcp-front` entry point:

```bash
python3 -c "import zipfile,sys; z=zipfile.ZipFile(sys.argv[1]); \
print(len([n for n in z.namelist() if n.startswith('ai_memory_front/')]), 'front-door modules')" \
  /tmp/dist/ai_memory_system-*.whl        # expect 10, not 0
```

The `[mcp-front]` extra adds only the OAuth layer and the proxy — no `ollama`, no `faiss`.
It does **not** exclude `neo4j`: the Bolt driver is a base dependency of the distribution
(`pyproject.toml` `dependencies`), so `pip` installs that wheel on this box. Spec §9.1
records the same correction.

What the separation actually guarantees — and this is the property the topology rests on,
not the absence of a wheel — is that the driver is never *imported*, never configured and
never usable here: `ai_memory_front/` imports nothing from `ai_memory` or `neo4j`
(enforced in a subprocess by
`tests/test_mcp_front_store.py::test_mcp_front_never_imports_the_graph_client`), no Neo4j
credentials are in §2's environment file, and the tunnel carries one HTTP port, not Bolt.
An attacker with code execution on this instance gets a driver with nothing to point it at.

## 2. Environment file (mode 600)

```bash
sudo install -d -m 0755 /etc/ai-memory
sudo install -o ai-memory -g ai-memory -m 0600 /dev/null /etc/ai-memory/mcp.env
sudo tee /etc/ai-memory/mcp.env >/dev/null <<'EOF'
AI_MEMORY_MCP_PUBLIC_URL=https://mcp.example.net/mcp
AI_MEMORY_MCP_PASSPHRASE=<a long passphrase you will type in a browser>
AI_MEMORY_MCP_AUTH_STATE=/var/lib/ai-memory/mcp-auth.json
AI_MEMORY_MCP_SHARED_SECRET=<32+ random bytes, identical to the home box's mcp.env>
AI_MEMORY_MCP_CIMD_ALLOWLIST=claude.ai,claude.com,anthropic.com
AI_MEMORY_MCP_UPSTREAM=http://127.0.0.1:8765
EOF
sudo chmod 600 /etc/ai-memory/mcp.env
```

Generate the shared secret once, on either box:
`python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.

**`AI_MEMORY_MCP_PUBLIC_URL`'s path must not collide with a reserved OAuth path.** The
reserved paths are `/.well-known/oauth-protected-resource` (and its `/mcp`-suffixed
form), `/.well-known/oauth-authorization-server`, `/authorize`, `/register`, `/token` and
`/consent`; the proxy route is always registered last, so a collision can only ever
*shadow the proxy*, never the reverse — it cannot open an auth hole. But a mistyped public
URL (e.g. ending in `/token` instead of `/mcp`) silently makes the intended `/mcp` path
404 or return a confusing OAuth-guard error instead of reaching the graph, with nothing
at startup to catch it. After changing this value, confirm the proxy is actually live:
`curl -s -o /dev/null -w '%{http_code}\n' -XPOST https://mcp.example.net/mcp` should be
`401` (no bearer token), not `404`.

**The Caddyfile's allowlist is a second, independent place this path is hardcoded.**
`@allowed path /mcp …` in `examples/mcp-front/Caddyfile` must literally contain whatever
path you put in `AI_MEMORY_MCP_PUBLIC_URL` — the app derives its own routing from the
environment variable, but Caddy does not read that variable, so if you change the path you
must edit both files or Caddy 404s the connector before the app ever sees the request (the
same symptom as the collision above, different cause).

## 3. Service and Caddy

```bash
sudo cp examples/mcp-front/ai-memory-mcp-front.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now ai-memory-mcp-front

# Caddy's own unit shares the app's journald namespace (README §7). Write the drop-in
# BEFORE Caddy is installed -- see the note below for why this beats `systemctl edit`:
sudo mkdir -p /etc/systemd/system/caddy.service.d
printf '[Service]\nLogNamespace=ai-memory-mcp-front\n' \
  | sudo tee /etc/systemd/system/caddy.service.d/override.conf >/dev/null

# Caddy, from the official repo
sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | sudo gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
sudo apt-get update && sudo apt-get install -y caddy
systemctl show caddy -p LogNamespace          # must print LogNamespace=ai-memory-mcp-front

sudo cp examples/mcp-front/Caddyfile /etc/caddy/Caddyfile     # edit the hostname + email
sudo caddy validate --config /etc/caddy/Caddyfile             # REQUIRED, see warning below
sudo systemctl reload caddy
```

**Place the drop-in before installing Caddy, rather than `systemctl edit` after.** An
earlier version of this section said to run `systemctl edit caddy` and paste the override
in — but the Debian package starts Caddy in its own postinst, so that instruction is a race
against an event that has already happened by the time you can type. A drop-in file is read
when the unit is first *loaded*, so writing it first means the package's own start already
has the namespace and there is no ordering to get wrong. Confirm with `systemctl show caddy
-p LogNamespace` rather than assuming.

**The Caddyfile has now been machine-validated** — `caddy validate` was run against Caddy
**v2.11.4** and returned `Valid configuration`, with only a cosmetic "input is not
formatted" warning (`caddy fmt --overwrite` silences it). That removes the earlier caveat
that every directive was correct only as far as it could be read by eye. Keep running
`caddy validate --config /etc/caddy/Caddyfile` anyway after any edit: it is cheap, and it
is the only check between a typo and a front door that does not start. `systemctl reload
caddy` must still be confirmed to serve `/mcp` with a `401` for an unauthenticated request
before the instance is left unattended.

Note the success criterion is **401, not 404 and not 502**. A `502` means Caddy is fine and
nothing is listening on `127.0.0.1:8080` — the app is not running, or you are checking
before §1 finished. A `404` is the path-collision symptom described in §2.

Credential headers (`Authorization`, `Cookie`, `Set-Cookie`, `Proxy-Authorization`) are
redacted from Caddy's own access log **by default**; nothing in this Caddyfile needs to
strip them, and nothing here touches what Caddy forwards to the app, so the bearer token
still reaches `/mcp` unmodified. `X-AI-Memory-Subject` is discarded if a client sends one
by the app itself (`ai_memory_front/proxy.py` `_DROP_REQUEST_HEADERS`), not by Caddy.

**Caddy is the sole ingress to the app's loopback port.** All three source-IP uses on this
box — the access log line, the consent page's wrong-passphrase lockout bucket (5 failures
per IP per 300 s) and the `/authorize` admission cap (10 pending authorizations per IPv4
address or IPv6 /64) — read `scope["client"]`, and *nothing in this repo parses
`X-Forwarded-For`*. uvicorn does it once, before any of this code runs: `cli.py` builds
`uvicorn.Config(...)` without `proxy_headers` or `forwarded_allow_ips`, and uvicorn
defaults those to `True` and `127.0.0.1` (`uvicorn/config.py:356-357`), wrapping the app in
`ProxyHeadersMiddleware` (`:527`). That middleware walks the header in reverse and returns
the first hop **not** in `forwarded_allow_ips` — so behind Caddy it yields the real client,
and from a peer it does not trust it ignores the header entirely.

```
loopback peer, XFF "198.51.100.5"                -> 198.51.100.5
loopback peer, XFF "203.0.113.99, 198.51.100.5"  -> 198.51.100.5   (forgery ignored)
loopback peer, no XFF                            -> 127.0.0.1
DIRECT peer 198.51.100.7, XFF "10.0.0.1"         -> 198.51.100.7   (header refused)
```

`forwarded_allow_ips` is what makes the last row safe, and it trusts `127.0.0.1` only —
which is exactly the sole-ingress assumption, enforced in one place. Do not put another
local proxy, load balancer, or debug tool in front of or beside Caddy on this instance, and
do not bind the app to anything but loopback. If a second trusted proxy ever *is* required,
`FORWARDED_ALLOW_IPS` is the one knob to widen; do not reintroduce header parsing in the
application.

The `/authorize` admission cap depends on this more sharply than the other two. If the
header stops reaching uvicorn from a peer it trusts, every caller resolves to the *proxy's*
address, and a per-source cap keyed on that would be one global cap any caller could fill
to lock you out. So the app never caps a peer that is not a globally routable address — it
lets the request through and logs, at most once a minute:

```
/authorize admission cap NOT applied: peer '127.0.0.1' is not a globally routable address ...
```

That line on a deployed box means the chain above is broken; the usual causes are
`reverse_proxy localhost:8080` (Caddy may connect over `::1`, which `127.0.0.1` does not
trust — keep the literal `127.0.0.1:8080` this Caddyfile uses), a `FORWARDED_ALLOW_IPS` that
no longer names Caddy's address, or a request made on the box straight to port 8080. It
cannot warn about a *public* shared address: put a CDN or load balancer in front of Caddy
without listing it in Caddy's `trusted_proxies` and every caller shares that device's
address — and its 10-record allowance.

## 4. sshd — the tunnel account

`GatewayPorts no` so the forward binds the instance's loopback only, and the home key is
restricted to that one port:

```
# /etc/ssh/sshd_config
PasswordAuthentication no
GatewayPorts no
ClientAliveInterval 30
ClientAliveCountMax 3

# Scoped to this one account, not a global default -- see the authorized_keys note below
# for why AllowTcpForwarding alone is not enough.
Match User ai-memory-tunnel
    AllowTcpForwarding remote
    PermitListen 127.0.0.1:8765
    AllowAgentForwarding no
    AllowStreamLocalForwarding no
    PermitTTY no
```

**If you put this in `/etc/ssh/sshd_config.d/` instead of the main file, end the file with
`Match all`.** Ubuntu's `sshd_config` carries its `Include /etc/ssh/sshd_config.d/*.conf` at
the *top*, and a `Match` block runs until the next `Match` or the end of the parse — not the
end of the file it was written in. Without the reset, every directive in the remainder of the
main `sshd_config` silently becomes conditional on `User ai-memory-tunnel`. Verify the scoping
directly rather than reading it back:

```bash
sudo sshd -t                       # syntax, BEFORE restarting anything
sudo sshd -T -C user=ai-memory-tunnel,host=localhost,addr=127.0.0.1 | grep -E 'forwarding|permitlisten'
sudo sshd -T -C user=ubuntu,host=localhost,addr=127.0.0.1 | grep -E 'forwarding|permittty'
```

The first must show `allowtcpforwarding remote` and `permitlisten 127.0.0.1:8765`; the second
must still be unrestricted. Note that socket-activated sshd re-reads its config per connection,
but a standalone `sshd -D` (see the alternate-port note below) does not — restart it.

```bash
sudo useradd --create-home --shell /usr/sbin/nologin ai-memory-tunnel
sudo install -d -o ai-memory-tunnel -g ai-memory-tunnel -m 0700 /home/ai-memory-tunnel/.ssh
```

`/home/ai-memory-tunnel/.ssh/authorized_keys` — one line, exactly:

```
restrict,port-forwarding,permitlisten="127.0.0.1:8765" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA... ai-memory-tunnel@home
```

`restrict` disables everything (pty, agent forwarding, X11, exec); `port-forwarding` puts
back only forwarding; `permitlisten="127.0.0.1:8765"` allows exactly the one reverse bind,
on exactly the loopback host the tunnel unit's `-R 127.0.0.1:8765:127.0.0.1:8765`
(`examples/systemd/ai-memory-tunnel.service`) actually requests. `port-forwarding` still
permits *local* (`-L`) forwarding with no restriction of its own — `permitlisten` only
constrains `-R`, so the key alone would still let this account open a connection to
anything the instance can reach: the EC2 IMDS endpoint, or `127.0.0.1:8080` directly,
bypassing Caddy and forging `X-Forwarded-For` into the consent lockout (§3's sole-ingress
warning depends on nothing else reaching that port). The `Match User ai-memory-tunnel`
block above is what actually closes it, scoped to this one account rather than a global
default every account would otherwise inherit: `AllowStreamLocalForwarding no` blocks
Unix-socket forwarding, and only `AllowTcpForwarding remote` is granted, which permits
`-R` (what the tunnel needs) but not `-L`.

### Verifying the restrictions actually hold

Do not take the config's word for it. Every line below should be run once against the
deployed instance, from the home box, with the tunnel key:

```bash
K="-i ~/.ssh/mcp_front_tunnel -o IdentitiesOnly=yes -o BatchMode=yes"
ssh $K ai-memory-tunnel@<instance> id                       # -> "This account is currently not available"
ssh $K -N -R 127.0.0.1:9999:127.0.0.1:8765 ai-memory-tunnel@<instance>   # -> remote port forwarding failed
```

`-L` needs care: **`ssh -N -L` only opens a listener on your side, so it succeeds even when the
server forbids the forward.** The denial appears when a connection is actually opened through
it, so you must push traffic to test it at all:

```bash
ssh $K -N -L 19999:169.254.169.254:80 ai-memory-tunnel@<instance> &
curl -m 8 http://127.0.0.1:19999/latest/meta-data/     # -> administratively prohibited: open failed
```

Both `-L` probes — the EC2 IMDS above and `-L …:127.0.0.1:8080`, which would bypass Caddy — must
be refused by the server, not merely fail to connect. That is what proves `AllowTcpForwarding
remote` is in force and not just present in a file.

### If your network blocks outbound TCP/22 to the instance

Some ISPs blackhole port 22 to a destination after a handful of SSH connections, as an
SSH-brute-force mitigation. The symptom is specific and easy to misread as an AWS or instance
fault: connections to `:22` time out at TCP connect while `:443` to the same host is instant,
a reboot changes nothing, and the security group is provably correct. Diagnose it in one shot
with a TCP traceroute comparing two ports to the same host — if `:22` gets no response at your
ISP's first hop while `:443` traces all the way, the packets never left your network:

```bash
sudo mtr --tcp --port 22  -c 10 --report --no-dns <instance>
sudo mtr --tcp --port 443 -c 10 --report --no-dns <instance>
```

Use at least 10 probes; at `-c 3` ICMP rate-limiting is noisy enough to mislead.

The fix is a second sshd on another port. **Do not add the port by overriding `ssh.socket`'s
`ListenStream=`** — resetting it with an empty `ListenStream=` and re-adding values made
`ssh.socket` fail to start outright, leaving *nothing* listening on either port, on two separate
instances. Run an independent unit instead and leave the shipped socket-activated sshd on 22
untouched, so a mistake here cannot cost you port 22:

```ini
# /etc/systemd/system/sshd-alt.service
[Unit]
Description=OpenSSH server on alternate port 2222
After=network.target
[Service]
Type=simple
RuntimeDirectory=sshd
RuntimeDirectoryMode=0755
RuntimeDirectoryPreserve=yes
ExecStartPre=/usr/sbin/sshd -t
ExecStart=/usr/sbin/sshd -D -p 2222
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
```

`RuntimeDirectory=sshd` is load-bearing: without it sshd exits 255 with `Missing privilege
separation directory: /run/sshd`, and the unit only ever starts by luck, if something else
happens to create `/run/sshd` first. Open the new port in the security group (from the home IP
only), and give the tunnel unit `-p 2222`. Confirm it survives a reboot before relying on it —
an alternate SSH path that does not come back unattended is not an access path.

## 5. Security group

- 443 from anywhere (the connector), 80 from anywhere (ACME HTTP challenge only).
- 22 from the home box's IP only.
- If §4's alternate SSH port was needed, that port from the home box's IP only as well.
  It is the tunnel's actual path, so losing it loses the tunnel, not just your shell.
- **Outbound: ACME (80/443 to Let's Encrypt), DNS, and 443 to the CIMD allowlist**
  (`AI_MEMORY_MCP_CIMD_ALLOWLIST`, default `claude.ai, claude.com, anthropic.com`).
  Nothing else.

  That third rule is not optional padding — omitting it disables the connector's
  *recommended* auth path. Client ID Metadata Documents are what `docs/HARNESSES.md`
  step 2 tells the operator to choose and what MCP rev 2026-07-28 prefers over DCR, and
  `ai_memory_front/clients.py::fetch_cimd` resolves them with an HTTPS GET to the client's
  metadata URL on the **first** `/authorize` for a given CIMD client (cached thereafter).
  Block it and that fetch times out and `get_client` turns the transport error into `None`.
  Measured, with egress to the allowlist blackholed:

  ```
  GET /authorize  -> 400 {"error":"invalid_request",
                          "error_description":"Client ID 'https://claude.ai/...' not found"}
  journalctl      -> ai_memory_front WARNING CIMD fetch for https://claude.ai/... failed:
                     ConnectTimeout: timed out
  ```

  So the failure is `400 invalid_request` at **`/authorize`**, on the very first request of
  the flow — it never reaches `/token`, and the `401 invalid_client` you might expect there
  is not what you will see. The confusing part is the message: "Client ID … not found" is
  what an unresolvable CIMD URL and a genuinely unregistered client both produce, so the
  status code alone does not distinguish a firewall problem from a client problem. The
  `WARNING` line above is what does — always check the journal before assuming the client is
  at fault. Nothing is cached on failure, so unblocking egress fixes it on the next attempt
  with no state to clear.

  This is the only outbound request the application itself makes, and it is narrow by
  construction: HTTPS only, no redirects followed, a 64 KiB body cap, a short timeout, the
  host checked against the allowlist *before* any resolution, and every resolved address
  checked to be globally routable — so it cannot be steered at link-local metadata, RFC 1918
  space or loopback (`check_cimd_url`, and spec §9.5).

## 6. Home side

Run `ai-memory-mcp.service` and `ai-memory-tunnel.service` (see
`examples/systemd/README.md`).

### One-time: mint a probe credential

A public DCR client, PKCE by hand, and the token exchange — one time, from the home box:

```bash
mkdir -p ~/.ai-memory

# 1. Register a dedicated public client for the probe (capped at MAX_DCR_CLIENTS=5 total).
CLIENT_JSON=$(curl -s -X POST https://mcp.example.net/register \
  -H 'Content-Type: application/json' \
  -d '{"client_name": "mcp-front-probe",
       "redirect_uris": ["https://localhost:8912/callback"],
       "grant_types": ["authorization_code", "refresh_token"],
       "response_types": ["code"], "token_endpoint_auth_method": "none"}')
export CLIENT_ID=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["client_id"])' <<<"$CLIENT_JSON")

# 2. A PKCE S256 pair and a CSRF state, all local -- nothing sent yet.
VERIFIER=$(python3 -c 'import secrets; print(secrets.token_urlsafe(64))')
CHALLENGE=$(python3 -c 'import sys,hashlib,base64
d=hashlib.sha256(sys.argv[1].encode()).digest()
print(base64.urlsafe_b64encode(d).rstrip(b"=").decode())' "$VERIFIER")
STATE=$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')

# 3. Open this URL in a browser, log in with the §2 passphrase, approve memory:read, and
#    copy the `code` value from the address bar after the redirect -- the redirect target
#    (localhost:8912) does not need to be listening; the code is in the URL either way.
echo "https://mcp.example.net/authorize?response_type=code&client_id=$CLIENT_ID&redirect_uri=https://localhost:8912/callback&code_challenge=$CHALLENGE&code_challenge_method=S256&state=$STATE&resource=https://mcp.example.net/mcp&scope=memory:read"

# 4. Paste the copied code below and exchange it for tokens.
read -r -p "code=" CODE
export TOKENS=$(curl -s -X POST https://mcp.example.net/token \
  -d grant_type=authorization_code -d "code=$CODE" \
  -d redirect_uri=https://localhost:8912/callback \
  -d "client_id=$CLIENT_ID" -d "code_verifier=$VERIFIER" \
  -d resource=https://mcp.example.net/mcp)

# 5. Save the credentials file (mode 600 -- it holds the refresh token) and seed the
#    initial access token; refresh_probe_token.py enforces 0600 on the token file itself
#    from here on, but the first write should not rely on that. TOKENS and CLIENT_ID
#    must be `export`ed above (steps 1 and 4) -- a plain shell variable, unexported, is
#    not visible to the python3 child process below and os.environ[...] raises KeyError.
install -m 600 /dev/null ~/.ai-memory/probe-credentials.json
python3 -c 'import json,os,sys
t = json.loads(os.environ["TOKENS"])
json.dump({"client_id": os.environ["CLIENT_ID"], "client_secret": None,
           "refresh_token": t["refresh_token"],
           "resource": "https://mcp.example.net/mcp"},
          open(os.path.expanduser("~/.ai-memory/probe-credentials.json"), "w"))
' 
install -m 600 /dev/null ~/.ai-memory/probe-token
python3 -c 'import json,os
t = json.loads(os.environ["TOKENS"])
open(os.path.expanduser("~/.ai-memory/probe-token"), "w").write(t["access_token"])
'
```

`token_endpoint_auth_method: none` registers a public client, so `probe-credentials.json`'s
`client_secret` stays `null`; `resource` is the same canonical URL as
`AI_MEMORY_MCP_PUBLIC_URL`. This is a one-time step — from here on, the cron entries below
keep both files current on their own.

### Cron: refresh, then probe

Access tokens from this OAuth layer live 8 hours; an hourly probe with nothing renewing
that token would go red every day by design. `refresh_probe_token.py` exchanges the
stored refresh token for a new access/refresh pair well inside that window and rewrites
both files — refresh tokens rotate on every use, so the new one must be persisted or the
next refresh fails for good; on any error it leaves both files untouched rather than
clobbering a still-valid token:

```cron
7  */4 * * * /path/to/ai-memory-system/venv/bin/python /path/to/ai-memory-system/examples/mcp-front/refresh_probe_token.py --base-url https://mcp.example.net --credentials-file "$HOME/.ai-memory/probe-credentials.json" --token-file "$HOME/.ai-memory/probe-token"
17 *    * * * /path/to/ai-memory-system/venv/bin/python /path/to/ai-memory-system/examples/mcp-front/probe.py --base-url https://mcp.example.net --token-file "$HOME/.ai-memory/probe-token"
```

Both scripts print nothing and exit 0 on success; both print (`probe.py` to stdout,
`refresh_probe_token.py` to stderr) and exit 1 on any failure. cron's own default
behaviour — mail whatever a job writes to stdout or stderr — is already the alerting
mechanism for both, so a silent hour from either job is an actually healthy hour, not a
hung cron job papering over an expired token: the refresh job is what makes that claim
true, by keeping `probe-token` current before it can go stale.

The probe's two legs exercise different depths on purpose: `prm` only proves the front
door and its certificate are up; `stats` is the full-chain check — a real tool call that
has to cross Caddy, the OAuth proxy, the SSH tunnel and the home MCP server to succeed, so
it is what actually catches a dead tunnel while the front door itself still looks healthy.

## 7. Log retention (14 days, spec §9.2)

One log stream, journald, retained by one namespace-scoped policy. Both the app
(`ai-memory-mcp-front.service`, `LogNamespace=ai-memory-mcp-front`) and Caddy (via the
`systemctl edit caddy` override in §3, same `LogNamespace=`) write to it — Caddy's `log {
output stderr … }` sends its JSON access log there instead of to a file Caddy would never
actually rotate.

**Why not a Caddy file with `roll_keep_for`, as an earlier draft of this file did:** Caddy
only deletes *rolled* files, and only rolls a file once it exceeds `roll_size`. A
single-operator front door does not write 10 MiB of JSON access log in any realistic
timeframe, so nothing rolls, nothing is ever deleted, and `roll_keep_for` never fires — it
is a ceiling on an event that does not occur. journald deletes on a schedule, not on a size
threshold reached by chance, so it is the actual retention mechanism here:

```bash
sudo mkdir -p /etc/systemd/journald@ai-memory-mcp-front.conf.d
sudo tee /etc/systemd/journald@ai-memory-mcp-front.conf.d/retention.conf >/dev/null <<'EOF'
[Journal]
Storage=persistent
MaxFileSec=1day
MaxRetentionSec=14day
EOF
sudo systemctl restart systemd-journald@ai-memory-mcp-front
```

All three settings are load-bearing, not just the last one:

- `MaxRetentionSec=14day` is the actual 14-day bound, but journald enforces it only at a
  file boundary — it deletes whole archived journal files, never individual entries within
  one, so a bound with no file boundaries to act on does nothing.
- `MaxFileSec=1day` is what creates those boundaries: it forces the namespace to roll to a
  new file once a day regardless of size, so there is always a file older than 14 days for
  `MaxRetentionSec` to actually delete. Its default (one month) would let entries sit in an
  open file for weeks past the intended bound.
- `Storage=persistent` is what makes retention mean anything at all: journald's default,
  `auto`, only persists to `/var/log/journal` if that directory already exists, and falls
  back to the volatile `/run` tmpfs otherwise — wiped on every reboot regardless of the two
  settings above. Most minimal cloud images do not create `/var/log/journal`.

Read the combined stream with `journalctl --namespace=ai-memory-mcp-front` (plain
`journalctl -u ai-memory-mcp-front`, in §3 and §8, shows **nothing** once
`LogNamespace=` is set — the namespace flag is required every time).

**What this stream carries, and does not:** the app's own access-log middleware
(`ai_memory_front/logging.py`) never logs request bodies, query strings, or the
`Authorization`/`Cookie`/`X-AI-Memory-Subject` headers — verified by test. Caddy's JSON
access log is not that careful by default: it records the full request URI, including the
query string (the `/authorize` and `/consent` GETs carry `state_key`; `/consent`'s redirect
response carries the authorization `code` in a `Location` response header), so the
Caddyfile's `log` block explicitly deletes `request>uri`, `request>headers` and
`resp_headers` before the line is written — without that filter, the OAuth state key and
authorization code would land in this stream for the full 14 days.

**This has a real cost, taken deliberately.** For a request the app never sees — anything
the Caddyfile's catch-all `handle { respond 404 }` rejects — Caddy's entry is the *only*
record that request ever happened, and with `request>uri` deleted that entry keeps the
source IP, method and `404` status but not the path that was probed. On a public instance
whose entire ingress story is a path allowlist, "what did they try" is exactly what that
field was for. We keep the field deleted anyway: a narrower fix (e.g. a `query` filter that
scrubs only `state`/`code` and keeps the rest of the path) is the same denylist shape Task 8
rejected for `redact_headers` — it fails open the moment some future parameter carries a
secret, where deleting the whole field cannot. Losing the edge-404 request path is the
price of keeping the authorization code and state key off disk for 14 days, not a free
win.

## 8. Rotation

- **Passphrase:** edit `/etc/ai-memory/mcp.env`, `systemctl restart ai-memory-mcp-front`.
  Existing tokens keep working; a new authorization needs the new passphrase.
- **Shared secret:** change it in *both* `mcp.env` files and restart both services within
  the ±300 s window, or accept a short 401 window on `/mcp`.
- **Tokens:** `sudo rm /var/lib/ai-memory/mcp-auth.json && sudo systemctl restart
  ai-memory-mcp-front` revokes every token and registration; Claude re-registers on the
  next `401 invalid_client`. **This also destroys the §6 probe credential** — the DCR
  client registration and refresh token `refresh_probe_token.py` depends on live in the
  same store — so the refresh cron starts failing (`invalid_client`/`invalid_grant`) right
  after this command, silently until the next mail. Re-run §6's one-time bootstrap
  afterwards to re-mint `probe-credentials.json` and `probe-token`.
- **Certificate:** Caddy's job. The hourly probe's `prm` leg is what notices a failure.
