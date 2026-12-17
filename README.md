# signal-trader

Telegram signal listener (read-only) + Bybit USDT-perpetual auto-trader, packaged for a Render background worker in Frankfurt.

- `listener.py` reads the three signal channels and calls `signal_exec.py` (`plan` when `LISTENER_DRY=1`, otherwise `execute`).
- `supervisor.sh` keeps the listener alive and runs `signal_exec.py manage` every 60s (`manage --dry-run` while `LISTENER_DRY=1`).
- Code lives in the repo root; mutable state lives on the persistent disk: `TG_LISTENER_DATA=/var/data/telegram`, `TG_BYBIT_DIR=/var/data/bybit`.
- Secrets come only from environment variables (`TG_API_ID`, `TG_API_HASH`, `TG_STRING_SESSION`, `BYBIT_API_KEY`, `BYBIT_API_SECRET`, `SIGNAL_WEBHOOK_URL`, `SIGNAL_WEBHOOK_SECRET`). Nothing secret is committed.

## Cutover notes
1. Deploy with `LISTENER_DRY=1` (shadow mode) and a NEW Telegram StringSession (fresh QR login) so it never shares the box listener's session.
2. Before switching `LISTENER_DRY` off, copy the current `ledger.json` from the box onto `/var/data/bybit/ledger.json` and stop the box listener, so trades are never executed twice.
