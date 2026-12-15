# Scheduling `ai-memory nightly` with a systemd user timer

`ai-memory nightly` publishes the boilerplate set, re-embeds every Fact against it, rebuilds
the `RELATED_TO` edge layer under a new `rule_version` and deletes edges from older rules
(spec §7.5). Nothing schedules it by default; these two units run it daily at 03:30 local time.

## Install

```bash
# 1. numpy is needed by the edge rebuild (optional extra `edges`)
/path/to/ai-memory-system/venv/bin/pip install 'ai-memory-system[edges]'

# 2. copy the units and adjust the three paths in the .service file
mkdir -p ~/.config/systemd/user
cp examples/systemd/ai-memory-nightly.service examples/systemd/ai-memory-nightly.timer ~/.config/systemd/user/
#    - Environment=AI_MEMORY_DIR=…   directory holding .env.neo4j
#    - WorkingDirectory=…            your checkout
#    - ExecStart=…/venv/bin/ai-memory the venv with the edges extra

# 3. preview the edge rebuild, run the job once by hand, then enable the timer.
#    `ai-memory nightly` has NO dry mode: `systemctl start` below is a real re-embed
#    and edge cutover. The only preview is the edge step alone:
/path/to/ai-memory-system/venv/bin/ai-memory edges --dry-run
systemctl --user daemon-reload
systemctl --user start ai-memory-nightly.service     # REAL run (publish + re-embed + cutover); watch with journalctl
systemctl --user enable --now ai-memory-nightly.timer
systemctl --user list-timers ai-memory-nightly.timer
```

## Check

```bash
journalctl --user -u ai-memory-nightly.service -n 40
ai-memory stats        # edges_stale_rule must be 0 and rule_version incremented after each run
```

The JSON report of the last run lands in `~/.ai-memory/nightly-last.json`.
A failed re-embed stops the job before the edge rebuild (exit 1); the previous edges stay in place.

---

# The MCP server and its tunnel

`ai-memory mcp --transport http` serves the memory graph over MCP on `127.0.0.1:8765`;
`ai-memory-tunnel.service` carries that one port to the AWS front door over SSH. The
front door runs the OAuth layer and the reverse proxy (see the `mcp-front` plan); it holds
no graph credentials.

## Install

```bash
# 1. the mcp extra (the MCP SDK; needs Python >= 3.10)
/path/to/ai-memory-system/venv/bin/pip install -e '.[mcp]'

# 2. the environment file — mode 600, it holds the HMAC shared secret
install -m 600 /dev/null ~/.ai-memory/mcp.env
cat >> ~/.ai-memory/mcp.env <<'EOF'
AI_MEMORY_MCP_ASSISTANT=Claude
AI_MEMORY_MCP_PUBLIC_URL=https://mcp.example.net/mcp
AI_MEMORY_MCP_SHARED_SECRET=<the same 32+ byte random string as the instance>
AI_MEMORY_GUARD_URL=http://127.0.0.1:9373/scan
AI_MEMORY_GUARD_THRESHOLD=40
EOF
# systemd does NOT expand `%h`, `%i` or any other `%` specifier inside an EnvironmentFile
# — only in the unit file itself. Write absolute paths here. The quarantine file needs no
# entry at all: it defaults to <AI_MEMORY_DIR>/mcp-quarantine.jsonl.

# 3. copy the units and edit the paths and <instance> host
cp examples/systemd/ai-memory-mcp.service examples/systemd/ai-memory-tunnel.service \
   ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ai-memory-mcp.service
systemctl --user enable --now ai-memory-tunnel.service
```

## Check

```bash
systemctl --user status ai-memory-mcp.service ai-memory-tunnel.service
journalctl --user -u ai-memory-mcp.service -n 40
# the server answers only with a valid signed subject header; a bare curl must 401:
curl -s -o /dev/null -w '%{http_code}\n' -XPOST http://127.0.0.1:8765/mcp    # 401
```

Review quarantined writes with `jq . ~/.ai-memory/mcp-quarantine.jsonl`. Nothing reads
that file back automatically; it is an owner-review queue.
