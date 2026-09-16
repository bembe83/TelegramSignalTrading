#!/usr/bin/env python3
"""Export a one-line recap of Telegram trading signals.

The script deliberately trusts the Telegram channel messages rather than reconstructing
price action. A message matching SIGNAL_PATTERNS['create_market'] creates a signal.
Later messages matching a single SIGNAL_PATTERNS['tp_sl_hit'] pattern are associated
with the original signal through Telegram's reply/link (reply_to_msg_id).

Expected create_market capture groups:
    1 = BUY/SELL (Russian купить/продать are also normalized)
    2 = symbol
    3 = entry price

Expected tp_sl_hit capture groups (either form is accepted):
    named: (?P<outcome>...) and (?P<pips>...)
    positional: group 1 = TP1/TP2/TP3/SL, group 2 = pips

If several updates reply to the same original signal, the highest TP wins:
    SL < TP1 < TP2 < TP3
So TP2 replaces TP1, TP3 replaces TP2, and a later/lower update never downgrades it.

Output example:
    2026-09-04 10:32:11 BUY XAUUSD @3528.50 TP2 | +100 pips
"""

import argparse
import ast
import asyncio
import configparser
import json
import os
import re
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv, dotenv_values
from telethon import TelegramClient

load_dotenv()


def env(*names, default=None):
    for name in names:
        value = os.getenv(name)
        if value not in (None, ""):
            return value
    return default


def read_flat_config(path: str) -> dict:
    """Read the channel config.

    The copy-trading channel files use dotenv-style KEY=VALUE syntax, including
    quoted multiline values such as SIGNAL_PATTERNS.  python-dotenv already
    handles that format correctly, so use it instead of reconstructing multiline
    values manually.  Standard INI sections are still supported as a fallback.
    """
    if not path:
        return {}

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    text = p.read_text(encoding="utf-8-sig")

    # Standard INI with explicit [sections].
    if re.search(r"^\s*\[[^]]+\]", text, flags=re.M):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(text)
        result = dict(parser.defaults())
        for section in parser.sections():
            result.update(dict(parser[section]))
        return {str(k).upper(): v for k, v in result.items()}

    # Flat channel configs are dotenv-compatible.  This correctly parses:
    # SIGNAL_PATTERNS='{
    #   "create_market": "...",
    #   "tp_sl_hit": "..."
    # }'
    values = dotenv_values(dotenv_path=p)
    return {
        str(k).upper(): v
        for k, v in values.items()
        if k is not None and v is not None
    }


def parse_signal_patterns(raw_patterns):
    """Parse SIGNAL_PATTERNS from JSON or Python-literal text.

    This intentionally matches the parser used by the copy-trading monitor so
    the same channel configuration files can be reused unchanged.
    """
    if not raw_patterns:
        return {}

    if isinstance(raw_patterns, dict):
        return raw_patterns

    text = str(raw_patterns).strip()

    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            parsed = ast.literal_eval(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    # Repair single backslashes that are not valid JSON escapes. This mirrors
    # the working parser in the copy-trading script.
    normalized = re.sub(r'(?<!\\)\\(?![\\"/bfnrtu])', r'\\\\', text)
    parsed = json.loads(normalized)
    if not isinstance(parsed, dict):
        raise ValueError("SIGNAL_PATTERNS must resolve to a dictionary.")

    return parsed


# Backwards-compatible alias used internally by older revisions of this tool.
def parse_mapping(value) -> dict:
    return parse_signal_patterns(value)

def get_pattern(patterns: dict, name: str) -> Optional[str]:
    """Accept {'create_market':'rx'} or {'create_market': {'patterns':['rx']}}."""
    item = patterns.get(name)
    if not item:
        return None
    if isinstance(item, str):
        return item
    if isinstance(item, (list, tuple)):
        return item[0] if item else None
    if isinstance(item, dict):
        vals = item.get("patterns") or item.get("pattern")
        if isinstance(vals, str):
            return vals
        if isinstance(vals, (list, tuple)) and vals:
            return vals[0]
    return None


def parse_dt(text: str, tz: ZoneInfo, end_of_day=False) -> datetime:
    text = text.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        suffix = "23:59:59.999999" if end_of_day else "00:00:00"
        dt = datetime.fromisoformat(f"{text}T{suffix}")
    else:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def normalize_side(value: str) -> str:
    v = value.strip().upper()
    if v in ("BUY", "КУПИТЬ"):
        return "BUY"
    if v in ("SELL", "ПРОДАТЬ"):
        return "SELL"
    return v


def normalize_outcome(value: str) -> str:
    v = str(value).strip().upper().replace(" ", "")
    if v in ("SL", "STOPLOSS", "STOP-LOSS", "STOP_LOSS"):
        return "SL"
    m = re.search(r"(?:TP)?([123])", v)
    if m:
        return f"TP{m.group(1)}"
    raise ValueError(f"Unsupported outcome '{value}'. Expected TP1, TP2, TP3 or SL.")


def format_pips(value: str) -> str:
    value = str(value).strip()
    # Preserve the number reported by the channel, adding a sign only if absent.
    if not value:
        return "?"
    if value[0] not in "+-":
        value = "+" + value
    return value


@dataclass
class Hit:
    label: str
    pips: str
    time_utc: datetime
    message_id: int


@dataclass
class Signal:
    message_id: int
    time_utc: datetime
    side: str
    symbol: str
    entry: str
    hits: list[Hit] = field(default_factory=list)

    def final_hit(self) -> Optional[Hit]:
        if not self.hits:
            return None
        # Never downgrade an already reached target. This handles multiple replies
        # (TP1 -> TP2 -> TP3) linked to the same create_market message.
        priority = {"SL": 0, "TP1": 1, "TP2": 2, "TP3": 3}
        return max(self.hits, key=lambda h: (priority.get(h.label, -1), h.time_utc))


def extract_create(match: re.Match) -> tuple[str, str, str]:
    """Extract side, symbol and entry from create_market.

    Preferred named groups: (?P<side>...), (?P<symbol>...), (?P<entry>...).
    Positional fallback matches the existing copy-trading configs:
        group 1 = BUY/SELL
        group 2 = symbol
        group 3 = entry
    """
    gd = match.groupdict()
    side = gd.get("side") or (match.group(1) if match.lastindex and match.lastindex >= 1 else None)
    symbol = gd.get("symbol") or (match.group(2) if match.lastindex and match.lastindex >= 2 else None)
    entry = gd.get("entry") or (match.group(3) if match.lastindex and match.lastindex >= 3 else None)
    if not all((symbol, side, entry)):
        raise ValueError("create_market must capture side, symbol and entry (groups 1/2/3 or named groups).")
    return str(symbol).upper(), normalize_side(str(side)), str(entry)


def extract_outcome_hit(match: re.Match) -> tuple[str, str]:
    """Extract TP1/TP2/TP3/SL and pips from one shared outcome pattern."""
    gd = match.groupdict()
    outcome = gd.get("outcome") or gd.get("result") or gd.get("hit")
    pips = gd.get("pips")
    if outcome is None and match.lastindex and match.lastindex >= 1:
        outcome = match.group(1)
    if pips is None and match.lastindex and match.lastindex >= 2:
        pips = match.group(2)
    if outcome is None or pips is None:
        raise ValueError(
            "tp_sl_hit must capture outcome and pips "
            "(groups 1/2 or named groups 'outcome'/'pips')."
        )

    label = normalize_outcome(outcome)
    raw_pips = str(pips).strip()
    if label == "SL" and raw_pips and raw_pips[0] not in "+-":
        raw_pips = "-" + raw_pips
    elif label.startswith("TP"):
        raw_pips = format_pips(raw_pips)
    return label, raw_pips


async def run(args):
    cfg = read_flat_config(args.config) if args.config else {}

    def cfg_setting(*names, default=None):
        """Read channel-specific settings from the supplied INI/config only."""
        for name in names:
            value = cfg.get(name.upper())
            if value not in (None, ""):
                return value
        return default

    # Common Telegram credentials live in .env and are shared by all channels.
    api_id = env("API_ID", "TELEGRAM_API_ID")
    api_hash = env("API_HASH", "TELEGRAM_API_HASH")
    phone = env("TELEGRAM_PHONE_NUMBER", "PHONE_NUMBER", "TELEGRAM_PHONE")

    # Channel-specific values live in the supplied INI/config.
    channel_override = args.channel
    channel_id = cfg_setting("CHAT_ID")
    channel_name = cfg_setting("CHAT_NAME")
    channel_username = cfg_setting("CHAT_USERNAME", "CHANNEL_NAME", "CHANNEL_USERNAME")
    db_source = cfg_setting("DB_SOURCE", default="search")
    channel = channel_override or channel_id or channel_username

    missing_common = [
        name for name, value in (("API_ID", api_id), ("API_HASH", api_hash), ("PHONE_NUMBER", phone))
        if not value
    ]
    if missing_common:
        raise SystemExit(
            "Missing common Telegram credential(s) in .env: " + ", ".join(missing_common)
        )
    if not channel:
        raise SystemExit("Missing CHAT_ID/CHAT_USERNAME in the channel config (or use --channel).")

    patterns = parse_mapping(cfg_setting("SIGNAL_PATTERNS"))
    create_src = get_pattern(patterns, "create_market")
    outcome_src = get_pattern(patterns, "tp_sl_hit") or get_pattern(patterns, "tp_hit")
    if not create_src:
        raise SystemExit("SIGNAL_PATTERNS must contain 'create_market'.")
    if not outcome_src:
        raise SystemExit("SIGNAL_PATTERNS must contain 'tp_sl_hit' (or legacy 'tp_hit').")

    create_re = re.compile(create_src, re.I | re.M)
    outcome_re = re.compile(outcome_src, re.I | re.M)

    tz = ZoneInfo(args.timezone or cfg_setting("SIGNAL_TIMEZONE", default="UTC"))
    start_raw = args.start or cfg_setting("START_DATE")
    end_raw = args.end or cfg_setting("END_DATE")
    if not start_raw or not end_raw:
        raise SystemExit("Specify START_DATE/END_DATE in config or use --start/--end.")

    start_local = parse_dt(start_raw, tz, False)
    end_local = parse_dt(end_raw, tz, True)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)

    safe_chat_name = re.sub(r'[<>:"/\\|?*]', '_', str(channel_name)).strip()
    output = args.output or cfg_setting("OUTPUT_FILE", default=f"{safe_chat_name}_{args.start}_{args.end}.txt")
    # Match the copytrade monitor: reuse the per-source Telethon session unless explicitly overridden.
    session = env("TELEGRAM_SESSION", default=f"session_{db_source}")

    client = TelegramClient(session, int(api_id), api_hash)
    signals: list[Signal] = []
    by_message_id: dict[int, Signal] = {}
    orphan_updates = 0

    try:
        await client.start(phone=phone)

        async def resolve_entity():
            """Resolve the chat exactly like telegram_signal_monitor_mt.py."""
            candidates = []

            if channel_override:
                override_text = str(channel_override).strip()
                if re.fullmatch(r"-?\d+", override_text):
                    numeric_id = int(override_text)
                    candidates.append(numeric_id)
                    if numeric_id > 0:
                        candidates.append(int(f"-100{numeric_id}"))
                else:
                    candidates.append(override_text)
            else:
                if channel_id:
                    chat_id_text = str(channel_id).strip()
                    if re.fullmatch(r"-?\d+", chat_id_text):
                        numeric_id = int(chat_id_text)
                        candidates.append(numeric_id)
                        if numeric_id > 0:
                            candidates.append(int(f"-100{numeric_id}"))
                    else:
                        candidates.append(chat_id_text)

                if channel_username:
                    candidates.append(str(channel_username).strip())

            errors = []
            for candidate in candidates:
                try:
                    entity_obj = await client.get_entity(candidate)
                    print(f"Resolved chat target using: {candidate}")
                    return entity_obj
                except Exception as exc:
                    errors.append(f"{candidate}: {exc}")

            raise ValueError(
                "Unable to resolve chat from CHAT_ID/CHAT_USERNAME. " + " | ".join(errors)
            )

        entity = await resolve_entity()
        print(f"Using Telethon session: {session}")
        print(f"Reading messages from: {getattr(entity, 'title', None) or getattr(entity, 'username', None) or getattr(entity, 'id', entity)}")

        messages = []
        async for msg in client.iter_messages(entity, offset_date=end_utc + timedelta(seconds=1)):
            when = msg.date.astimezone(timezone.utc)
            if when < start_utc:
                break
            if when <= end_utc:
                messages.append(msg)

        # Oldest -> newest so the original signal is already known when a reply arrives.
        for msg in reversed(messages):
            text = (msg.raw_text or "").strip()
            if not text:
                continue
            when = msg.date.astimezone(timezone.utc)

            create_match = create_re.search(text)
            if create_match:
                symbol, side, entry = extract_create(create_match)
                sig = Signal(msg.id, when, side, symbol, entry)
                signals.append(sig)
                by_message_id[msg.id] = sig
                continue

            outcome_match = outcome_re.search(text)
            if not outcome_match:
                continue

            reply_id = getattr(getattr(msg, "reply_to", None), "reply_to_msg_id", None)
            target = by_message_id.get(reply_id) if reply_id else None
            if target is None:
                orphan_updates += 1
                continue

            label, pips = extract_outcome_hit(outcome_match)
            target.hits.append(Hit(label, pips, when, msg.id))
    finally:
        await client.disconnect()

    signals.sort(key=lambda s: s.time_utc)
    with open(output, "w", encoding="utf-8") as f:
        for sig in signals:
            dt = sig.time_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")
            hit = sig.final_hit()
            if hit:
                outcome = hit.label
                pips = hit.pips
            else:
                outcome = "OPEN/NO HIT"
                pips = "-"
            f.write(f"{dt} {sig.side} {sig.symbol} @{sig.entry} {outcome} | {pips} pips\n")

    print(f"Done: {len(signals)} signals written to {output}")
    if orphan_updates:
        print(f"Warning: {orphan_updates} TP/SL update message(s) were ignored because they were not linked/replied to a collected create_market message.")


def build_parser():
    p = argparse.ArgumentParser(description="Export Telegram signal outcomes to a linear TXT recap")
    p.add_argument("config", nargs="?", help="Channel .ini/.env config containing SIGNAL_PATTERNS")
    p.add_argument("--channel", help="Override CHAT_ID/CHAT_USERNAME")
    p.add_argument("--start", help="YYYY-MM-DD or ISO datetime")
    p.add_argument("--end", help="YYYY-MM-DD or ISO datetime")
    p.add_argument("--timezone", help="Timezone for input dates/output, e.g. Europe/Rome")
    p.add_argument("--output", help="Output TXT path")
    return p


if __name__ == "__main__":
    asyncio.run(run(build_parser().parse_args()))
