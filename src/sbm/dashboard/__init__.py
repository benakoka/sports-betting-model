"""Phone dashboard: a small read-only web app over the shared SQLite file.

Served on the server at 127.0.0.1 and published to Ben's devices only through
Tailscale (`tailscale serve`), so the public firewall stays SSH-only.
"""
