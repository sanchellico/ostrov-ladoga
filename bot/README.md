# Villa Ladoga availability bot

Runs on `wp-server` as `villa-ladoga-bot.service`.

Telegram: [@Villa_ladoga_bot](https://t.me/Villa_ladoga_bot)

## Commands
- `/start` — first user becomes admin
- `/dates` — list busy ranges
- `/busy 10.09.2026 14.09.2026` — mark busy
- `/free 10.09.2026 14.09.2026` — free range
- `/clear` — clear all busy dates

Updates `/var/www/villa-ladoga/availability.json` used by the site calendar.

## Ops
```bash
systemctl status villa-ladoga-bot
journalctl -u villa-ladoga-bot -f
```

Token lives only on server: `/root/villa-ladoga-bot/config.json` (chmod 600).
