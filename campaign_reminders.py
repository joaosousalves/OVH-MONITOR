"""Annual indicative OVH sale reminders. SMTP only; no OVH calls or purchases."""
from __future__ import annotations

import argparse
from datetime import date, datetime
import fcntl
import json
import logging
import os
from pathlib import Path
import stat
import tempfile
from zoneinfo import ZoneInfo

from ksle_monitor import mail_config, send_mail

DIRECTORY = Path("/var/lib/ovh-campaign-reminders")
TZ = ZoneInfo("Europe/Lisbon")
LOG = logging.getLogger("ovh-campaign-reminders")
# Dates are indicative owner-selected planning dates, NOT official OVH dates.
CAMPAIGNS = (
    ("spring", "Spring Flash Sale", "final de março / início de abril", ((3, 15), (3, 27))),
    ("summer", "Summer Deals", "junho a agosto", ((5, 18), (5, 29))),
    ("autumn", "Autumn / Tech Days", "outubro", ((9, 17), (9, 28))),
    ("black-friday", "Black Friday / Cyber Monday", "meados de novembro / início de dezembro", ((11, 3), (11, 14))),
)
CATCHUP_DAYS = 3


def reminders(year):
    return [(date(year, month, day), campaign, name, window, index)
            for campaign, name, window, dates in CAMPAIGNS
            for index, (month, day) in enumerate(dates, 1)]


def upcoming(today):
    return sorted(r for year in (today.year, today.year + 1)
                  for r in reminders(year) if r[0] >= today)


def due(today):
    return [r for r in reminders(today.year)
            if 0 <= (today - r[0]).days <= CATCHUP_DAYS]


def message(reminder, *, test=False):
    scheduled, campaign, name, window, index = reminder
    subject = f"[OVH {'TESTE' if test else 'CAMPANHAS'}] {name} - aviso {index}/2"
    prefix = "EMAIL DE TESTE - nenhum aviso real registado.\n\n" if test else ""
    body = (
        prefix +
        f"Campanha: {name}\n"
        f"Período habitual (estimado): {window}\n"
        f"Data prevista deste aviso: {scheduled:%d/%m/%Y}\n\n"
        "As datas são indicativas, baseadas em campanhas anteriores. "
        "Não constituem confirmação oficial da OVH nem garantem descontos ou stock.\n\n"
        "Páginas a acompanhar:\n"
        "https://www.ovhcloud.com/pt/deals/\n"
        "https://eco.ovhcloud.com/pt/kimsufi/\n\n"
        "Verificar se os timers do OVH-MONITOR estão ativos, "
        "se os limites de compra continuam adequados e se o método de pagamento está válido.\n"
        "Este aviso não altera políticas, quotas, credenciais ou serviços "
        "e não efetua encomendas.\n"
    )
    return subject, body


def read_state(path):
    if path.is_symlink():
        raise ValueError("Reminder journal symlink forbidden")
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("Reminder journal must be private")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") != 1 or not isinstance(raw.get("events"), dict):
        raise ValueError("Invalid reminder journal")
    events = raw["events"]
    if any(not isinstance(key, str) or value not in ("sending", "sent") for key, value in events.items()):
        raise ValueError("Invalid reminder journal entries")
    return events


def save_state(path, events):
    temp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as handle:
            temp = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            json.dump({"schema": 1, "events": events}, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def run(directory=DIRECTORY, *, today=None, notify=None):
    today = datetime.now(TZ).date() if today is None else today
    if notify is None:
        notify = lambda subject, body: send_mail(mail_config(), subject, body)
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("Reminder state directory must be private")
    path = directory / "reminders.json"
    fd = os.open(directory / "reminders.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_mode & 0o077:
            raise ValueError("Unsafe reminder lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        events = read_state(path)
        for reminder in due(today):
            scheduled, campaign, name, _, index = reminder
            key = f"{scheduled.year}:{campaign}:{index}"
            if key in events:
                if events[key] == "sending":
                    LOG.warning("SMTP outcome uncertain for %s; no duplicate automatic send", key)
                continue
            # Validate mail configuration before reserving when using real SMTP.
            # Persist before send: an uncertain delivery is not retried blindly.
            events[key] = "sending"
            save_state(path, events)
            notify(*message(reminder))
            events[key] = "sent"
            save_state(path, events)
            LOG.info("Campaign reminder sent: %s (%s)", name, key)
        next_events = upcoming(today)
        LOG.info("Campaign reminder check complete; next scheduled date: %s", next_events[0][0])
        return 0
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="List upcoming reminder dates; no email or state writes")
    mode.add_argument("--test-email", action="store_true", help="Send one clearly labelled test email; no state writes")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    today = datetime.now(TZ).date()
    try:
        if args.list:
            for day, _, name, _, index in upcoming(today):
                print(f"{day.isoformat()} Europe/Lisbon | {name} | aviso {index}/2")
            return 0
        if args.test_email:
            send_mail(mail_config(), *message(upcoming(today)[0], test=True))
            LOG.info("Test campaign email sent; no real reminder marked")
            return 0
        config = mail_config() if due(today) else None
        return run(today=today, notify=lambda subject, body: send_mail(config, subject, body))
    except Exception as exc:
        LOG.error("Campaign reminder failed: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
