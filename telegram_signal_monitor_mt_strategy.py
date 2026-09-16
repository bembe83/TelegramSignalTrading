#!/usr/bin/env python3
import asyncio
import ast
import configparser
import json
import os
import re
import sqlite3
import sys
import warnings
from datetime import datetime, timezone

from dotenv import load_dotenv
from telethon import TelegramClient, events

load_dotenv()

API_ID = os.getenv("TELEGRAM_API_ID")
API_HASH = os.getenv("TELEGRAM_API_HASH")
PHONE_NUMBER = os.getenv("TELEGRAM_PHONE_NUMBER", "+1234567890")

DB_PATH = os.getenv("DATABASE_PATH", "telegram_signals.db")

CHAT_CONFIG = None
CHANNEL_USERNAME = None
CHANNEL_ID = None
CHAT_ENTITY = None
MSG_ID_POSTFIX = ""
SIGNAL_PATTERNS = None
DB_SOURCE = None
BROKER = None
SYMBOL_POSTFIX = ""
TRADING_PLATFORM = "MT5"
TERMINAL_INPUT_FOLDER = None
TERMINAL_OUTPUT_FOLDER = None
DEFAULT_VOLUME = 0.1

# Optional two-leg TP1/TP2 strategy. Disabled by default for backward compatibility.
ENABLE_TP_SPLIT = False
TP1_VOLUME_PERCENT = 90.0
TP2_VOLUME_PERCENT = 10.0
VOLUME_STEP = 0.01
TP1_GROUP_INDEX = None
TP2_GROUP_INDEX = None
PIP_SIZE = 0.1
TP1_DISTANCE_PIPS = 50.0
TP2_DISTANCE_PIPS = 100.0
POST_TP1_SL_OFFSET_PIPS = 10.0

# Telegram connection recovery. Recovery age is intentionally short for fast markets.
AUTO_RECONNECT = True
RECONNECT_DELAY_SECONDS = 2.0
RECONNECT_MAX_DELAY_SECONDS = 30.0
RECOVERY_MAX_AGE_SECONDS = 10.0

DIRECTION_GROUP = 1
SYMBOL_GROUP = 2
PRICE_GROUP = 3
SL_GROUP_INDEXES = [4]
TP_GROUP_INDEXES = [5]
SYMBOL_MAPPING = {}

def read_config_section(config_file):
    """Read flat key/value config files or standard INI files."""
    with open(config_file, "r", encoding="utf-8") as handle:
        raw_text = handle.read()

    if re.search(r"^\s*\[", raw_text, re.MULTILINE):
        parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
        parser.optionxform = str
        parser.read_string(raw_text)
        return dict(parser["DEFAULT"])

    section = {}
    lines = raw_text.splitlines()
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        i += 1

        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue

        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if value and value[0] in ("'", '"') and not value.endswith(value[0]):
            quote = value[0]
            value_lines = [value]
            while i < len(lines):
                continuation = lines[i]
                value_lines.append(continuation)
                i += 1
                if continuation.rstrip().endswith(quote):
                    break
            value = "\n".join(value_lines)
        elif value and value[0] not in ("'", '"'):
            value = re.split(r"\s(?=[#;])", value, maxsplit=1)[0].strip()

        section[key] = value

    return section


def parse_signal_patterns(raw_patterns):
    """Parse SIGNAL_PATTERNS from JSON or Python-literal text."""
    if not raw_patterns:
        return {}

    text = raw_patterns.strip()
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

    normalized = re.sub(r"(?<!\\)\\(?![\\\"/bfnrtu])", r"\\\\", text)
    parsed = json.loads(normalized)
    if not isinstance(parsed, dict):
        raise ValueError("SIGNAL_PATTERNS must resolve to a dictionary.")
    return parsed


def parse_symbol_mapping(raw_mapping):
    """Parse SYMBOL_MAPPING from JSON or Python-literal text."""
    if not raw_mapping:
        return {}

    text = raw_mapping.strip()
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

    normalized = re.sub(r"(?<!\\)\\(?![\\\"/bfnrtu])", r"\\\\", text)
    parsed = json.loads(normalized)
    if not isinstance(parsed, dict):
        raise ValueError("SYMBOL_MAPPING must resolve to a dictionary.")
    return parsed

def _parse_bool(raw, default=False):
    """Parse common truthy/falsy configuration values."""
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _parse_optional_int(raw):
    """Parse an optional integer configuration value."""
    if raw is None or str(raw).strip() == "":
        return None
    return int(str(raw).strip())


def _parse_group_indexes(raw, default):
    """Parse a comma-separated list of regex group indexes from a config string."""
    if not raw:
        return default
    indexes = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            try:
                indexes.append(int(part))
            except ValueError:
                pass
    return indexes if indexes else default

def load_chat_config(config_file):
    """Load chat-specific configuration from INI file."""
    global CHANNEL_USERNAME, CHANNEL_ID, SIGNAL_PATTERNS, DB_SOURCE, CHAT_CONFIG, MSG_ID_POSTFIX
    global BROKER, SYMBOL_POSTFIX, TRADING_PLATFORM
    global TERMINAL_INPUT_FOLDER, TERMINAL_OUTPUT_FOLDER, DEFAULT_VOLUME
    global ENABLE_TP_SPLIT, TP1_VOLUME_PERCENT, TP2_VOLUME_PERCENT, VOLUME_STEP
    global TP1_GROUP_INDEX, TP2_GROUP_INDEX, PIP_SIZE
    global TP1_DISTANCE_PIPS, TP2_DISTANCE_PIPS, POST_TP1_SL_OFFSET_PIPS
    global DIRECTION_GROUP, SYMBOL_GROUP, PRICE_GROUP
    global SL_GROUP_INDEXES, TP_GROUP_INDEXES, SYMBOL_MAPPING
    global AUTO_RECONNECT, RECONNECT_DELAY_SECONDS, RECONNECT_MAX_DELAY_SECONDS
    global RECOVERY_MAX_AGE_SECONDS

    if not os.path.exists(config_file):
        print(f"Error: Chat config file '{config_file}' not found.")
        sys.exit(1)

    try:
        section = read_config_section(config_file)

        CHANNEL_USERNAME = (section.get("CHAT_USERNAME") or section.get("CHANNEL_NAME") or "").strip()
        CHANNEL_ID = (section.get("CHAT_ID") or "").strip()
        DB_SOURCE = section.get("DB_SOURCE", "Unknown")
        BROKER = section.get("BROKER", "Unknown")
        SYMBOL_POSTFIX = section.get("SYMBOL_POSTFIX", "")
        MSG_ID_POSTFIX = section.get("MSG_ID_POSTFIX", "")
        DEFAULT_VOLUME = float(section.get("DEFAULT_VOLUME", 0.1))

        ENABLE_TP_SPLIT = _parse_bool(section.get("ENABLE_TP_SPLIT"), False)
        TP1_VOLUME_PERCENT = float(section.get("TP1_VOLUME_PERCENT", 90.0))
        TP2_VOLUME_PERCENT = float(section.get("TP2_VOLUME_PERCENT", 10.0))
        VOLUME_STEP = float(section.get("VOLUME_STEP", 0.01))
        TP1_GROUP_INDEX = _parse_optional_int(section.get("TP1_GROUP"))
        TP2_GROUP_INDEX = _parse_optional_int(section.get("TP2_GROUP"))
        PIP_SIZE = float(section.get("PIP_SIZE", 0.1))
        TP1_DISTANCE_PIPS = float(section.get("TP1_DISTANCE_PIPS", 50.0))
        TP2_DISTANCE_PIPS = float(section.get("TP2_DISTANCE_PIPS", 100.0))
        POST_TP1_SL_OFFSET_PIPS = float(section.get("POST_TP1_SL_OFFSET_PIPS", 10.0))

        AUTO_RECONNECT = _parse_bool(section.get("AUTO_RECONNECT"), True)
        RECONNECT_DELAY_SECONDS = max(0.5, float(section.get("RECONNECT_DELAY", 2.0)))
        RECONNECT_MAX_DELAY_SECONDS = max(
            RECONNECT_DELAY_SECONDS,
            float(section.get("RECONNECT_MAX_DELAY", 30.0)),
        )
        RECOVERY_MAX_AGE_SECONDS = max(
            0.0, float(section.get("RECOVERY_MAX_AGE_SECONDS", 10.0))
        )

        if ENABLE_TP_SPLIT:
            total_pct = TP1_VOLUME_PERCENT + TP2_VOLUME_PERCENT
            if abs(total_pct - 100.0) > 1e-9:
                raise ValueError(
                    f"TP1_VOLUME_PERCENT + TP2_VOLUME_PERCENT must equal 100 (got {total_pct})."
                )
            if TP1_VOLUME_PERCENT <= 0 or TP2_VOLUME_PERCENT <= 0:
                raise ValueError("Both TP split percentages must be greater than zero.")
            if VOLUME_STEP <= 0:
                raise ValueError("VOLUME_STEP must be greater than zero.")
            if PIP_SIZE <= 0:
                raise ValueError("PIP_SIZE must be greater than zero.")

        platform_from_config = (
            section.get("MARKET_TYPE")
            or section.get("MT_TYPE")
            or section.get("PLATFORM")
            or "MT5"
        )
        normalized_platform = str(platform_from_config).strip().upper()
        if normalized_platform in {"MT4", "MQL4", "4"}:
            TRADING_PLATFORM = "MT4"
            mql_folder = "MQL4"
        elif normalized_platform in {"MT5", "MQL5", "5"}:
            TRADING_PLATFORM = "MT5"
            mql_folder = "MQL5"
        else:
            raise ValueError(
                f"Invalid market type '{platform_from_config}'. Use MT4 or MT5."
            )

        if not CHANNEL_USERNAME and not CHANNEL_ID:
            raise ValueError("CHAT_USERNAME/CHANNEL_NAME or CHAT_ID is required.")

        patterns_str = section.get("SIGNAL_PATTERNS", "{}")
        SIGNAL_PATTERNS = parse_signal_patterns(patterns_str)

        symbol_mapping_str = section.get("SYMBOL_MAPPING", "{}")
        SYMBOL_MAPPING = parse_symbol_mapping(symbol_mapping_str)

        DIRECTION_GROUP = int(section.get("DIRECTION_GROUP", 1))
        SYMBOL_GROUP = int(section.get("SYMBOL_GROUP", 2))
        PRICE_GROUP = int(section.get("PRICE_GROUP", 3))
        SL_GROUP_INDEXES = _parse_group_indexes(section.get("SL_GROUP"), [4])
        TP_GROUP_INDEXES = _parse_group_indexes(section.get("TP_GROUP"), [6])

        base_terminal_path = os.getenv(
            "MT_BASE_PATH",
            r"C:\\Users\\YourUsername\\AppData\\Roaming\\MetaQuotes\\Terminal",
        )
        TERMINAL_INPUT_FOLDER = f"{base_terminal_path}\\{BROKER}\\{mql_folder}\\Files\\input"
        TERMINAL_OUTPUT_FOLDER = f"{base_terminal_path}\\{BROKER}\\{mql_folder}\\Files\\output"

        CHAT_CONFIG = config_file
        print(f"Loaded chat configuration from: {config_file}")
        print(f"Monitoring chat username: {CHANNEL_USERNAME or 'N/A'}")
        print(f"Monitoring chat ID: {CHANNEL_ID or 'N/A'}")
        print(f"Database source: {DB_SOURCE}")
        print(f"Broker: {BROKER}")
        print(f"Trading platform: {TRADING_PLATFORM}")
        print(f"Message ID postfix: {MSG_ID_POSTFIX}")
        print(f"Symbol postfix: {SYMBOL_POSTFIX}")
        print(f"Default volume: {DEFAULT_VOLUME}")
        print(f"TP split enabled: {ENABLE_TP_SPLIT}")
        if ENABLE_TP_SPLIT:
            print(f"Requested TP split: TP1={TP1_VOLUME_PERCENT:g}% / TP2={TP2_VOLUME_PERCENT:g}%")
            print(f"Volume step: {VOLUME_STEP}")
            print(f"TP1 group: {TP1_GROUP_INDEX if TP1_GROUP_INDEX is not None else 'auto/fallback'}")
            print(f"TP2 group: {TP2_GROUP_INDEX if TP2_GROUP_INDEX is not None else 'auto/fallback'}")
            print(f"Pip size: {PIP_SIZE}")
            print(f"Post-TP1 TP2 stop offset: {POST_TP1_SL_OFFSET_PIPS:g} pips beyond BE")
        print(f"Direction group: {DIRECTION_GROUP}")
        print(f"Symbol group: {SYMBOL_GROUP}")
        print(f"Price group: {PRICE_GROUP}")
        print(f"SL group indexes: {SL_GROUP_INDEXES}")
        print(f"TP group indexes: {TP_GROUP_INDEXES}")
        print(f"Symbol mapping entries: {len(SYMBOL_MAPPING)}")
        print(f"Terminal input folder: {TERMINAL_INPUT_FOLDER}")
        print(f"Terminal output folder: {TERMINAL_OUTPUT_FOLDER}")
        print(f"Auto reconnect: {AUTO_RECONNECT}")
        print(f"Reconnect delay: {RECONNECT_DELAY_SECONDS:g}s (max {RECONNECT_MAX_DELAY_SECONDS:g}s)")
        print(f"Recovery max age: {RECOVERY_MAX_AGE_SECONDS:g}s")
    except Exception as exc:
        print(f"Error loading chat config: {exc}")
        sys.exit(1)


def normalize_signal_symbol(symbol):
    """Normalize a signal symbol to a key-safe uppercase format."""
    return re.sub(r"[^A-Za-z0-9._-]", "", (symbol or "").strip()).upper()


def sync_symbol_mappings_to_db():
    """Insert configured symbol mappings into DB if missing."""
    if not SYMBOL_MAPPING:
        return

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    inserted = 0
    for signal_symbol, mapped_symbol in SYMBOL_MAPPING.items():
        signal_key = normalize_signal_symbol(str(signal_symbol))
        mapped_value = str(mapped_symbol).strip()
        if not signal_key or not mapped_value:
            continue

        c.execute(
            """
            INSERT OR IGNORE INTO symbol_mappings (source, signal_symbol, mapped_symbol)
            VALUES (?, ?, ?)
            """,
            (DB_SOURCE, signal_key, mapped_value),
        )
        if c.rowcount > 0:
            inserted += 1

    conn.commit()
    conn.close()

    if inserted:
        print(f"Inserted {inserted} new symbol mapping(s) for source '{DB_SOURCE}'")


def get_mapped_symbol(signal_symbol):
    """Get mapped broker symbol for a normalized signal symbol from DB."""
    signal_key = normalize_signal_symbol(signal_symbol)
    if not signal_key:
        return None

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        """
        SELECT mapped_symbol
        FROM symbol_mappings
        WHERE source = ? AND signal_symbol = ?
        LIMIT 1
        """,
        (DB_SOURCE, signal_key),
    )
    row = c.fetchone()
    conn.close()

    if row and row[0]:
        return str(row[0]).strip()
    return None


def init_db():
    """Initialize the database with required tables."""
    from init_database import init_db as _init_db

    _init_db()


def save_message_to_db(msg_id, message_text, action=None, full_message=None):
    """Save one MT4 command ID to the database.

    msg_id must be the same ID written inside the JSON sent to MT4. This is
    important because the MT4 output/ticket updater matches records by msg_id.
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    timestamp = datetime.now().isoformat(sep=" ", timespec="seconds")
    c.execute(
        "INSERT OR REPLACE INTO messages (msg_id, message_text, timestamp, action, source, full_message) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (msg_id, message_text, timestamp, action, DB_SOURCE, full_message),
    )
    conn.commit()
    conn.close()


def save_commands_to_db(commands, message_text, fallback_action=None, full_message=None):
    """Save one DB row for every JSON command emitted to MT4.

    A split CREATE therefore stores <telegram_id>_tp1 and <telegram_id>_tp2,
    exactly matching the msg_id values used by the corresponding MT4 JSONs.
    Legacy/single commands still store one row.
    """
    for command_id, command in commands:
        command_action = command.get("action", fallback_action)
        save_message_to_db(
            str(command_id), message_text, command_action, full_message
        )
    print(
        f"[DB] Stored {len(commands)} emitted command row(s): "
        + ", ".join(str(command_id) for command_id, _ in commands)
    )


def is_message_processed(msg_id):
    """Return True if this Telegram message was already emitted/stored.

    For split strategy CREATEs there is intentionally no parent DB row: both
    child command IDs must already exist and be marked processed. This keeps
    DB msg_id aligned with the IDs MT4 actually receives while retaining
    duplicate protection after reconnect/restart.
    """
    msg_id = str(msg_id)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute("SELECT processed FROM messages WHERE msg_id = ?", (msg_id,))
    exact = c.fetchone()
    if exact and exact[0]:
        conn.close()
        return True

    c.execute(
        "SELECT msg_id, processed FROM messages WHERE msg_id IN (?, ?)",
        (f"{msg_id}_tp1", f"{msg_id}_tp2"),
    )
    rows = c.fetchall()
    conn.close()

    processed_children = {row[0] for row in rows if row[1]}
    return (
        f"{msg_id}_tp1" in processed_children
        and f"{msg_id}_tp2" in processed_children
    )


def parse_message_ids(input_str):
    """Parse comma/space separated message IDs and ranges."""
    message_ids = set()

    for part in re.split(r"[,\s]+", input_str.strip()):
        part = part.strip()
        if not part:
            continue

        if "-" in part:
            try:
                start, end = map(int, part.split("-", 1))
                message_ids.update(range(start, end + 1))
            except ValueError:
                print(f"Invalid range format: {part}")
        else:
            try:
                message_ids.add(int(part))
            except ValueError:
                print(f"Invalid message ID: {part}")

    return sorted(message_ids)


def sanitize_message_text(message_text):
    """Remove common markdown markers that can break regex parsing."""
    if not message_text:
        return ""
    return re.sub(r"[`*]+", "", message_text)


def resolve_symbol(signal_symbol):
    """Resolve symbol by DB mapping first, else fallback to UPPERCASE+postfix."""
    mapped_symbol = get_mapped_symbol(signal_symbol)
    if mapped_symbol:
        return mapped_symbol

    fallback_symbol = normalize_signal_symbol(signal_symbol)
    if SYMBOL_POSTFIX and not fallback_symbol.endswith(SYMBOL_POSTFIX):
        return f"{fallback_symbol}{SYMBOL_POSTFIX}"
    return fallback_symbol


def _pick_group(match, indexes):
    """Return the first non-empty group value matching any of the given indexes (OR semantics).
    Whitespace is stripped from the returned value."""
    for idx in indexes:
        if match.lastindex and match.lastindex >= idx:
            val = match.group(idx)
            if val:
                return re.sub(r"\s+", "", val)
    return None


def _get_group_value(match, index):
    """Return a stripped regex group value, or None when unavailable."""
    if index is None or not match.lastindex or match.lastindex < index:
        return None
    value = match.group(index)
    if not value:
        return None
    return re.sub(r"\s+", "", value)


def _round_to_step(value, step):
    """Round a positive volume to the nearest broker lot step."""
    if step <= 0:
        return value
    units = round(value / step)
    rounded = units * step
    decimals = max(0, len(str(step).split(".")[1]) if "." in str(step) else 0)
    return round(rounded, decimals + 2)


def calculate_split_volumes(total_volume):
    """Return executable TP1/TP2 volumes while preserving the total volume.

    TP2 is guaranteed at least one VOLUME_STEP when possible, because it is the
    runner leg. The remainder is assigned to TP1.
    """
    requested_tp2 = total_volume * TP2_VOLUME_PERCENT / 100.0
    tp2_volume = max(VOLUME_STEP, _round_to_step(requested_tp2, VOLUME_STEP))
    tp2_volume = min(tp2_volume, total_volume - VOLUME_STEP)
    tp1_volume = _round_to_step(total_volume - tp2_volume, VOLUME_STEP)

    if tp1_volume < VOLUME_STEP or tp2_volume < VOLUME_STEP:
        raise ValueError(
            f"DEFAULT_VOLUME={total_volume} is too small to split into two legs "
            f"with VOLUME_STEP={VOLUME_STEP}."
        )

    # Reconcile any floating/rounding difference on TP1.
    tp1_volume = round(total_volume - tp2_volume, 8)
    actual_tp1_pct = tp1_volume / total_volume * 100.0
    actual_tp2_pct = tp2_volume / total_volume * 100.0

    if abs(actual_tp1_pct - TP1_VOLUME_PERCENT) >= 0.5:
        print(
            "WARNING: requested TP split cannot be represented exactly with the configured volume step. "
            f"Requested {TP1_VOLUME_PERCENT:g}/{TP2_VOLUME_PERCENT:g}, "
            f"using {actual_tp1_pct:.1f}/{actual_tp2_pct:.1f} "
            f"({tp1_volume:g} + {tp2_volume:g} lots)."
        )

    return tp1_volume, tp2_volume


def _target_from_distance(side, reference_price, distance_pips):
    """Calculate a target from the signal reference price and channel pip convention."""
    if not reference_price:
        return 0.0
    distance = distance_pips * PIP_SIZE
    if side == "BUY":
        return reference_price + distance
    if side == "SELL":
        return reference_price - distance
    return 0.0


def build_strategy_orders(order_data, msg_id):
    """Expand one CREATE signal into TP1 and TP2 child orders when enabled."""
    if order_data.get("action") != "CREATE" or not ENABLE_TP_SPLIT:
        single = dict(order_data)
        single["msg_id"] = msg_id
        return [(msg_id, single)]

    tp1 = float(order_data.get("tp1") or 0.0)
    tp2 = float(order_data.get("tp2") or 0.0)
    if not tp1 or not tp2:
        print(
            f"WARNING: TP split requested for {msg_id}, but TP1/TP2 could not both be resolved. "
            "Falling back to the original single-order behavior."
        )
        single = dict(order_data)
        single["msg_id"] = msg_id
        single.pop("tp1", None)
        single.pop("tp2", None)
        single.pop("signal_price", None)
        return [(msg_id, single)]

    tp1_volume, tp2_volume = calculate_split_volumes(float(order_data["volume"]))
    base = dict(order_data)
    base.pop("tp1", None)
    base.pop("tp2", None)

    tp1_id = f"{msg_id}_tp1"
    tp2_id = f"{msg_id}_tp2"

    tp1_order = dict(base)
    tp1_order.update({
        "msg_id": tp1_id,
        "parent_msg_id": msg_id,
        "strategy_role": "TP1",
        "volume": tp1_volume,
        "tp": tp1,
    })

    tp2_order = dict(base)
    tp2_order.update({
        "msg_id": tp2_id,
        "parent_msg_id": msg_id,
        "strategy_role": "TP2",
        "volume": tp2_volume,
        "tp": tp2,
        # Metadata for the MT bridge/EA. The executor must apply this after TP1.
        "post_tp1_sl": {
            "enabled": True,
            "trigger_parent_leg": tp1_id,
            "trigger_price": tp1,
            "mode": "BE_OFFSET",
            "offset_pips": POST_TP1_SL_OFFSET_PIPS,
            "pip_size": PIP_SIZE,
        },
    })

    return [(tp1_id, tp1_order), (tp2_id, tp2_order)]


def extract_linked_message_id(message):
    """Return the replied-to message ID, or a Telegram message-link target."""
    reply_id = getattr(message, "reply_to_msg_id", None)
    if reply_id is None:
        reply_id = getattr(getattr(message, "reply_to", None), "reply_to_msg_id", None)
    if reply_id is not None:
        return str(reply_id) + MSG_ID_POSTFIX

    links = [getattr(entity, "url", "") or "" for entity in (getattr(message, "entities", None) or [])]
    links.append(message.text or "")
    for link in links:
        match = re.search(
            r"https?://(?:t\.me|telegram\.me)/(?:c/\d+|[A-Za-z][A-Za-z0-9_]+)/([0-9]+)(?=[/?#\s]|$)",
            link,
            re.IGNORECASE,
        )
        if match:
            return match.group(1) + MSG_ID_POSTFIX
    return None


def parse_signal_message(message_text, linked_msg_id=None):
    """Parse CREATE signals and configured break-even updates."""
    default_patterns = {
        "create_market": r"(BUY|SELL)\s+([A-Z0-9._/-]+)(?:\s+@?\s*([\d.]+))?\s+SL[:\s]+([\d.]+)\s+TP[:\s]+([\d.]+)",
    }

    configured_patterns = SIGNAL_PATTERNS or {}
    # A TP1 notification can be used to protect only the TP2 runner.
    # `update_tp1` is preferred for the split strategy; `update_to_be` remains
    # supported for backward compatibility with existing channel configs.
    tp1_update_pattern = configured_patterns.get("update_tp1")
    update_pattern = configured_patterns.get("update_to_be")
    matched_tp1_update = (
        tp1_update_pattern and re.search(tp1_update_pattern, message_text, re.IGNORECASE)
    )
    matched_be_update = (
        update_pattern and re.search(update_pattern, message_text, re.IGNORECASE)
    )
    if matched_tp1_update or matched_be_update:
        if not linked_msg_id:
            print("Ignoring stop update without a linked message ID")
            return None

        target_msg_id = linked_msg_id
        update_data = {
            "action": "SL_TO_BE",
            "linked_msg_id": target_msg_id,
            "broker": BROKER,
        }

        if ENABLE_TP_SPLIT:
            # Only the TP2 runner should be modified after TP1.
            target_msg_id = f"{linked_msg_id}_tp2"
            update_data["linked_msg_id"] = target_msg_id
            update_data["offset_pips"] = POST_TP1_SL_OFFSET_PIPS
            update_data["pip_size"] = PIP_SIZE
            update_data["mode"] = "BE_OFFSET"

        return update_data

    patterns = [configured_patterns.get("create_market", default_patterns["create_market"])]

    pending_pattern = configured_patterns.get("create_pending")
    if pending_pattern:
        patterns.append(pending_pattern)

    for pattern in patterns:
        match = re.search(pattern, message_text, re.IGNORECASE)
        if not match:
            continue

        # Extract using configured group indexes
        raw_side = re.sub(r"\s+", " ", (match.group(DIRECTION_GROUP) or "").strip()).upper()
        raw_symbol = match.group(SYMBOL_GROUP)
        raw_price_str = re.sub(r"\s+", "", (match.group(PRICE_GROUP) or ""))

        side = raw_side.split(" ", 1)[0]
        order_type = "MARKET"
        price = 0.0

        if "STOP" in raw_side or "LIMIT" in raw_side:
            order_type = raw_side.replace(" ", "")
            price = float(raw_price_str) if raw_price_str else 0.0

        raw_sl = _pick_group(match, SL_GROUP_INDEXES)
        raw_tp = _pick_group(match, TP_GROUP_INDEXES)
        sl = float(raw_sl) if raw_sl else 0.0
        tp = float(raw_tp) if raw_tp else 0.0
        signal_price = float(raw_price_str) if raw_price_str else 0.0

        # Dedicated TP1/TP2 regex groups are optional. If they are not
        # configured, keep the legacy TP as TP1 and derive missing targets
        # from the channel's standard pip distances.
        raw_tp1 = _get_group_value(match, TP1_GROUP_INDEX)
        raw_tp2 = _get_group_value(match, TP2_GROUP_INDEX)
        tp1 = float(raw_tp1) if raw_tp1 else tp
        tp2 = float(raw_tp2) if raw_tp2 else 0.0

        if ENABLE_TP_SPLIT:
            if not tp1:
                tp1 = _target_from_distance(side, signal_price, TP1_DISTANCE_PIPS)
            if not tp2:
                tp2 = _target_from_distance(side, signal_price, TP2_DISTANCE_PIPS)

        order_data = {
            "action": "CREATE",
            "symbol": resolve_symbol(raw_symbol),
            "type": order_type,
            "side": side,
            "volume": DEFAULT_VOLUME,
            "price": price,
            "sl": sl,
            "tp": tp,
            "broker": BROKER,
        }
        if ENABLE_TP_SPLIT:
            order_data["signal_price"] = signal_price
            order_data["tp1"] = tp1
            order_data["tp2"] = tp2
        if linked_msg_id is not None:
            order_data["linked_msg_id"] = linked_msg_id
        return order_data

    return None


def generate_json_file(order_data, msg_id):
    """Generate JSON file for terminal processing."""
    if not os.path.exists(TERMINAL_INPUT_FOLDER):
        os.makedirs(TERMINAL_INPUT_FOLDER)

    file_path = os.path.join(TERMINAL_INPUT_FOLDER, f"{msg_id}.json")
    with open(file_path, "w", encoding="utf-8") as handle:
        json.dump(order_data, handle, indent=2)

    print(f"Generated JSON file: {file_path}")


def emit_order_files(order_data, msg_id):
    """Write one legacy command or the two strategy child commands."""
    commands = build_strategy_orders(order_data, msg_id)
    for command_id, command in commands:
        generate_json_file(command, command_id)
    return commands


async def resolve_chat_entity(client):
    """Resolve a chat target from CHAT_ID or CHANNEL_USERNAME."""
    candidates = []

    if CHANNEL_ID:
        chat_id_text = CHANNEL_ID.strip()
        if re.fullmatch(r"-?\d+", chat_id_text):
            numeric_id = int(chat_id_text)
            candidates.append(numeric_id)
            if numeric_id > 0:
                candidates.append(int(f"-100{numeric_id}"))
        else:
            candidates.append(chat_id_text)

    if CHANNEL_USERNAME:
        candidates.append(CHANNEL_USERNAME)

    errors = []
    for candidate in candidates:
        try:
            entity = await client.get_entity(candidate)
            print(f"Resolved chat target using: {candidate}")
            return entity
        except Exception as exc:
            errors.append(f"{candidate}: {exc}")

    raise ValueError("Unable to resolve chat from CHAT_ID/CHAT_USERNAME. " + " | ".join(errors))


async def process_message(client, msg_id):
    """Fetch and process a specific message ID."""
    try:
        target = CHAT_ENTITY or CHANNEL_USERNAME
        message = await client.get_messages(target, ids=msg_id)
        if not message:
            print(f"Message {msg_id} not found")
            return

        msg_id = str(message.id) + MSG_ID_POSTFIX
        cleaned_text = sanitize_message_text(message.text or "")

        print(f"\nProcessing message ID: {msg_id}")
        print(f"Message text: {cleaned_text}")

        if is_message_processed(msg_id):
            print(f"Message {msg_id} already processed, skipping.")
            return

        order_data = parse_signal_message(cleaned_text, extract_linked_message_id(message))
        if not order_data:
            print(f"Message {msg_id} ignored - no supported signal with a valid target")
            return

        commands = emit_order_files(order_data, str(msg_id))
        save_commands_to_db(commands, cleaned_text, order_data["action"], cleaned_text)
        print(f"Successfully processed signal into {len(commands)} command(s): {commands}")
    except Exception as exc:
        print(f"Error processing message {msg_id}: {exc}")


async def fetch_and_process_messages(client, message_ids):
    """Fetch and process specific messages by ID for testing."""
    print(f"Fetching {len(message_ids)} messages for testing...")
    for msg_id in message_ids:
        await process_message(client, msg_id)


async def main():
    """Main function to monitor Telegram channel or test specific messages."""
    global CHAT_ENTITY

    if len(sys.argv) < 2:
        print("Usage:")
        print("  python3 telegram_signal_monitor.py <chat_config.ini> [message_ids]")
        print("Examples:")
        print("  python3 telegram_signal_monitor.py forex_signals.ini")
        print('  python3 telegram_signal_monitor.py forex_signals.ini "123,456"')
        sys.exit(1)

    chat_config_file = sys.argv[1]
    load_chat_config(chat_config_file)
    init_db()
    sync_symbol_mappings_to_db()

    # Test mode keeps the old one-shot behaviour.
    if len(sys.argv) > 2:
        message_ids = parse_message_ids(sys.argv[2])
        if not message_ids:
            print("No valid message IDs provided. Use format like '123,456' or '100-150'")
            return

        print(f"Test mode: Processing message IDs: {message_ids}")
        client = TelegramClient(f"session_{DB_SOURCE}", API_ID, API_HASH)
        await client.start(PHONE_NUMBER)
        try:
            CHAT_ENTITY = await resolve_chat_entity(client)
            await fetch_and_process_messages(client, message_ids)
        finally:
            await client.disconnect()
        return

    # Disable Telethon's internal reconnect loop so we can explicitly detect a
    # disconnect, log it, reconnect with backoff, and perform bounded recovery.
    client = TelegramClient(
        f"session_{DB_SOURCE}", API_ID, API_HASH, auto_reconnect=False
    )

    last_seen_message_id = None

    async def handle_message(message, recovered=False):
        """Process one Telegram message and remember the highest observed ID."""
        nonlocal last_seen_message_id

        raw_id = int(message.id)
        if last_seen_message_id is None or raw_id > last_seen_message_id:
            last_seen_message_id = raw_id

        msg_id = str(raw_id) + MSG_ID_POSTFIX
        cleaned_text = sanitize_message_text(message.text or "")
        prefix = "Recovered" if recovered else "New"
        print(f"{prefix} message received: {msg_id}")

        if is_message_processed(msg_id):
            print(f"Message {msg_id} already processed, skipping.")
            return

        order_data = parse_signal_message(cleaned_text, extract_linked_message_id(message))
        if not order_data:
            print(f"Message {msg_id} ignored - no supported signal with a valid target")
            return

        commands = emit_order_files(order_data, msg_id)
        save_commands_to_db(commands, cleaned_text, order_data["action"], cleaned_text)
        print(f"Processed signal into {len(commands)} command(s): {commands}")

    @client.on(events.NewMessage)
    async def handler(event):
        # Keep the handler broad across reconnects, then filter against the
        # resolved target here. Telethon event chat_id is stable.
        try:
            if CHAT_ENTITY is None:
                return
            target_id = getattr(CHAT_ENTITY, "id", None)
            event_chat_id = getattr(event, "chat_id", None)
            if target_id is not None and event_chat_id is not None:
                # Channels are commonly exposed as -100... in event.chat_id while
                # entity.id is the positive channel ID. Compare both forms.
                event_abs = abs(int(event_chat_id))
                target_abs = abs(int(target_id))
                if event_abs != target_abs and not str(event_abs).endswith(str(target_abs)):
                    return
            await handle_message(event.message, recovered=False)
        except Exception as exc:
            print(f"[Telegram] Error processing live message: {type(exc).__name__}: {exc}")

    async def recover_recent_messages(previous_last_id):
        """Recover only messages newer than previous_last_id and within max age."""
        nonlocal last_seen_message_id
        if previous_last_id is None or RECOVERY_MAX_AGE_SECONDS <= 0:
            return

        now = datetime.now(timezone.utc)
        recovered = []
        async for message in client.iter_messages(
            CHAT_ENTITY, min_id=previous_last_id, reverse=True
        ):
            recovered.append(message)

        if not recovered:
            print("[Recovery] No messages missed during disconnect.")
            return

        print(f"[Recovery] Found {len(recovered)} message(s) after ID {previous_last_id}.")
        for message in recovered:
            message_date = message.date
            if message_date.tzinfo is None:
                message_date = message_date.replace(tzinfo=timezone.utc)
            age = max(0.0, (now - message_date).total_seconds())
            if age <= RECOVERY_MAX_AGE_SECONDS:
                print(
                    f"[Recovery] Message {message.id} age={age:.2f}s -> PROCESS "
                    f"(max={RECOVERY_MAX_AGE_SECONDS:g}s)"
                )
                await handle_message(message, recovered=True)
            else:
                # Advance last_seen even for stale messages so they are not
                # reconsidered on the next reconnect.
                nonlocal_last = int(message.id)
                if last_seen_message_id is None or nonlocal_last > last_seen_message_id:
                    # Assignment is done via helper semantics below.
                    pass
                print(
                    f"[Recovery] Message {message.id} age={age:.2f}s -> SKIP STALE "
                    f"(max={RECOVERY_MAX_AGE_SECONDS:g}s)"
                )

        # The newest recovered ID becomes our reconnect watermark even if stale.
        if recovered:
            newest = max(int(m.id) for m in recovered)
            if last_seen_message_id is None or newest > last_seen_message_id:
                last_seen_message_id = newest

    retry_delay = RECONNECT_DELAY_SECONDS
    first_connection = True

    while True:
        disconnect_started = None
        previous_last_id = last_seen_message_id
        try:
            if first_connection:
                print("[Telegram] Connecting...")
                await client.start(PHONE_NUMBER)
                CHAT_ENTITY = await resolve_chat_entity(client)
                print(f"Monitoring Telegram channel: {CHANNEL_USERNAME or CHANNEL_ID}")
                print(f"Database source: {DB_SOURCE}")
                first_connection = False
            else:
                print("[Telegram] Reconnecting...")
                await client.connect()
                if not await client.is_user_authorized():
                    print("[Telegram] Session is no longer authorized; interactive login required.")
                    await client.start(PHONE_NUMBER)
                CHAT_ENTITY = await resolve_chat_entity(client)
                print("[Telegram] Reconnected successfully.")
                await recover_recent_messages(previous_last_id)

            retry_delay = RECONNECT_DELAY_SECONDS
            disconnect_started = datetime.now(timezone.utc)
            await client.run_until_disconnected()
            print("[Telegram] Connection lost/disconnected.")

        except (OSError, ConnectionError, asyncio.TimeoutError) as exc:
            print(f"[Telegram] Connection error: {type(exc).__name__}: {exc}")
        except asyncio.CancelledError:
            raise
        except KeyboardInterrupt:
            print("[Telegram] Stopped by user.")
            break
        except Exception as exc:
            print(f"[Telegram] Unexpected error: {type(exc).__name__}: {exc}")

        if not AUTO_RECONNECT:
            print("[Telegram] Auto reconnect disabled; stopping monitor.")
            break

        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass

        if disconnect_started is not None:
            downtime = (datetime.now(timezone.utc) - disconnect_started).total_seconds()
            print(f"[Telegram] Connection cycle ended after {downtime:.2f}s.")

        print(f"[Telegram] Reconnecting in {retry_delay:g}s...")
        await asyncio.sleep(retry_delay)
        retry_delay = min(retry_delay * 2.0, RECONNECT_MAX_DELAY_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
