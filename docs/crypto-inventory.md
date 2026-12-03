# Crypto inventory

Every place this repo uses cryptography, what it uses today, and how it could be swapped. Generic on purpose: no hostnames, keys or deployment details. Key locations are paths or setting names, never values.

| System / file | Purpose | Algorithm(s) today | Key location (path or setting name only) | Lifetime / rotation | PQ-ready? / swap plan | Owner |
|---|---|---|---|---|---|---|
| MCP HTTP endpoint (`claude_projects/mcp_server.py`, `Bearer`) | client auth for the Streamable HTTP server | static bearer token, 48 random alphanumerics from `/dev/urandom` (`install.sh`); compared with `hmac.compare_digest` (constant time) | config `token_file` (default `<config_dir>/mcp.token`, chmod 600; env `CLAUDE_PROJECTS_TOKEN_FILE`) | no expiry; rotate by replacing the file and restarting the MCP service | symmetric shared secret, ~285 bits: not exposed to Shor; nothing to swap | maintainer / operator |
| MCP HTTP transport | server listener | plain HTTP, bound to `127.0.0.1` by default (`mcp_host`, `mcp_port`) | n/a | n/a | TLS is the operator's tunnel or VPN (see next row); no TLS code in the server | operator |
| Remote access (tunnel or VPN chosen by the operator; `docs/deploy.md`) | transport for remote MCP clients | whatever the tunnel provides (typically TLS 1.3 at the edge) | tunnel credentials stay with the operator, not in this repo | per provider | prefer a provider whose edge offers hybrid X25519MLKEM768; check the origin leg too | operator |
| `bin/grok-bot-bridge` (runs `mcp-remote` under Node) | HTTPS client to the remote MCP URL | Node/OpenSSL defaults; no TLS version or curve pinning | token read from a file path argument into an env var (never argv) | follows the server token | Node versions built with OpenSSL 3.5+ negotiate X25519MLKEM768 by default; nothing pinned to block it | maintainer |
| Viewport (`systemd/claude-projects-vnc.service`, `claude-projects-novnc.service`) | sign-in viewport for a person | VNC password auth (RFB, DES challenge-response, 8-character limit); x11vnc listens on localhost only; noVNC/websockify in front | `<config_dir>/vncpass` (+ `vncpass.txt`), chmod 600 | `setup.rotate_viewport_password` replaces it after each shared sign-in; noVNC is on-demand on new installs | legacy, weak by design: keep it local-only behind the operator's tunnel/VPN (which supplies TLS); swap plan: tunnel-level auth in front of noVNC | maintainer |
| Desktop keyring (`systemd/claude-projects-keyring.service`) | unlocks gnome-keyring for the desktop app's own sign-in | gnome-keyring at-rest encryption (its own defaults) | `<config_dir>/keyring-pass`, chmod 600 | no expiry | owned by gnome-keyring; record only | upstream |
| Claude desktop package (`install.sh`, `claude_projects/setup.py`) | package authenticity | apt `signed-by` OpenPGP signature over HTTPS | vendor key downloaded to the apt keyrings dir | vendor-managed | follows the vendor's OpenPGP key; record only | upstream |
| Python dependencies (`requirements*.txt`) | supply chain | PyPI over HTTPS; git dependency pinned to a commit hash (SHA-1 object id) | n/a | n/a | record only | maintainer |
| GitHub Actions (`.github/workflows/*`) | CI supply chain | actions pinned to commit SHAs; gitleaks tarball checked with SHA-256 | n/a | n/a | record only | maintainer |
| Content hashes (`archive.py`, `core.py`, `policy.py`, `permissions.py`, `setup.py`) | integrity of archived/staged files, dedupe, stable ids | SHA-256; SHA-1 only for short non-security ids (card ids, proposal ids, change fingerprints) | n/a | n/a | not used for authentication or signing; no swap needed. New security uses must use SHA-256 or stronger | maintainer |
| Random names (`staging.py`, `setup.py`) | unguessable staging dirs, viewport passwords | Python `secrets` (OS CSPRNG) | n/a | n/a | n/a | maintainer |

There are no signing keys, JWTs or HMAC-signed payloads in this repo.

Swappability checklist:
- [x] Every algorithm choice (JWT alg, HMAC hash, signing scheme) is a config value read through one module, not a literal scattered in code. Not applicable today: no JWT, HMAC signing or signature scheme is used. If one is added, its algorithm goes in `claude_projects/config.py`.
- [x] TLS clients don't pin TLS 1.2 or specific curves; Node/Go defaults allow X25519MLKEM768 where the runtime supports it.
- [ ] SSH deploy keys are ed25519; servers run OpenSSH >= 10. Not part of this repo; tracked by the operator for their own hosts.
