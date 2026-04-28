import logging
import os
from typing import Optional, Tuple
from dotenv import load_dotenv
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    ConversationHandler,
    filters,
)
import requests

load_dotenv()

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

# ── Conversation states ───────────────────────────────────────────────────────
WAITING_FOR_LOCATION, WAITING_FOR_TEXT_LOCATION = range(2)

# ── Category map — OSM amenity/shop tags ─────────────────────────────────────
# Each entry maps to an Overpass filter: ("key", "value") or ("key", None) for any value
CATEGORIES = {
    "⛽ fuel station": ("amenity", "fuel"),
    "🛒 market":       ("shop",    "supermarket"),
    "💊 pharmacy":     ("amenity", "pharmacy"),
    "🏥 hospital":     ("amenity", "hospital"),
    "🏦 bank":         ("amenity", "bank"),
    "🍽️ restaurant":  ("amenity", "restaurant"),
    "☕ café":         ("amenity", "cafe"),
    "💈 barber":       ("shop",    "hairdresser"),
    "🏨 hotel":        ("tourism", "hotel"),
    "🏧 atm":          ("amenity", "atm"),
    "⛪ church":       ("amenity", "place_of_worship"),
    "🕌 mosque":       ("amenity", "place_of_worship"),
}

KEYWORD_MAP = {
    "fuel":        ("amenity", "fuel"),
    "petrol":      ("amenity", "fuel"),
    "gas":         ("amenity", "fuel"),
    "market":      ("shop",    "supermarket"),
    "supermarket": ("shop",    "supermarket"),
    "shop":        ("shop",    None),
    "store":       ("shop",    None),
    "pharmacy":    ("amenity", "pharmacy"),
    "chemist":     ("amenity", "pharmacy"),
    "hospital":    ("amenity", "hospital"),
    "clinic":      ("amenity", "clinic"),
    "bank":        ("amenity", "bank"),
    "atm":         ("amenity", "atm"),
    "restaurant":  ("amenity", "restaurant"),
    "food":        ("amenity", "restaurant"),
    "cafe":        ("amenity", "cafe"),
    "coffee":      ("amenity", "cafe"),
    "hotel":       ("tourism", "hotel"),
    "lodge":       ("tourism", "hotel"),
    "church":      ("amenity", "place_of_worship"),
    "mosque":      ("amenity", "place_of_worship"),
    "barber":      ("shop",    "hairdresser"),
    "salon":       ("shop",    "hairdresser"),
    "gym":         ("leisure", "fitness_centre"),
    "school":      ("amenity", "school"),
    "bakery":      ("shop",    "bakery"),
    "police":      ("amenity", "police"),
    "laundry":     ("shop",    "laundry"),
    "park":        ("leisure", "park"),
}

QUICK_MENU = [
    ["⛽ Fuel Station", "🛒 Market",     "💊 Pharmacy"],
    ["🏥 Hospital",     "🏦 Bank",       "🍽️ Restaurant"],
    ["☕ Café",         "💈 Barber",     "🏨 Hotel"],
    ["🏧 ATM",          "⛪ Church",     "🕌 Mosque"],
]

# ── OpenStreetMap helpers (no API key needed) ─────────────────────────────────
OVERPASS_URL  = "https://overpass-api.de/api/interpreter"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
HEADERS       = {"User-Agent": "LocaBot/1.0 (telegram location bot)"}  # OSM requires a UA


def detect_type(text: str) -> Optional[Tuple[str, Optional[str]]]:
    t = text.lower().strip()
    if t in CATEGORIES:
        return CATEGORIES[t]
    for kw, osm_filter in KEYWORD_MAP.items():
        if kw in t:
            return osm_filter
    return None


def build_overpass_query(lat: float, lng: float, osm_key: str, osm_val: Optional[str], radius: int) -> str:
    """Build an Overpass QL query for nodes and ways around a point."""
    val_filter = f'="{osm_val}"' if osm_val else ""
    around = f"around:{radius},{lat},{lng}"
    return f"""
[out:json][timeout:15];
(
  node["{osm_key}"{val_filter}]({around});
  way["{osm_key}"{val_filter}]({around});
);
out center 5;
"""


def search_nearby(lat: float, lng: float, osm_filter: tuple, radius: int = 2000) -> list:
    osm_key, osm_val = osm_filter
    query = build_overpass_query(lat, lng, osm_key, osm_val, radius)

    try:
        r = requests.post(OVERPASS_URL, data={"data": query}, headers=HEADERS, timeout=20)
        r.raise_for_status()
        elements = r.json().get("elements", [])

        results = []
        for el in elements[:5]:
            tags = el.get("tags", {})
            # ways have a "center" key, nodes have lat/lon directly
            el_lat = el.get("lat") or el.get("center", {}).get("lat")
            el_lng = el.get("lon") or el.get("center", {}).get("lon")

            if not el_lat or not el_lng:
                continue

            name = tags.get("name") or tags.get("brand") or tags.get("operator") or "Unnamed"
            address_parts = filter(None, [
                tags.get("addr:housenumber"),
                tags.get("addr:street"),
                tags.get("addr:city"),
            ])
            address = ", ".join(address_parts) or "No address listed"

            results.append({
                "name":    name,
                "address": address,
                "lat":     el_lat,
                "lng":     el_lng,
                "phone":   tags.get("phone") or tags.get("contact:phone"),
                "website": tags.get("website") or tags.get("contact:website"),
            })

        return results

    except requests.exceptions.Timeout:
        raise RuntimeError("Search timed out. Please try again.")
    except requests.exceptions.ConnectionError:
        raise RuntimeError("No internet connection.")
    except Exception as e:
        logger.error(f"Overpass error: {e}")
        raise RuntimeError("Search failed. Please try again.")


def geocode(address: str) -> Optional[dict]:
    """Convert address text to coordinates using Nominatim (free, no key)."""
    try:
        r = requests.get(NOMINATIM_URL, params={
            "q": address, "format": "json", "limit": 1,
        }, headers=HEADERS, timeout=10)
        data = r.json()
        if data:
            return {
                "lat":   float(data[0]["lat"]),
                "lng":   float(data[0]["lon"]),
                "label": data[0].get("display_name", address),
            }
    except Exception as e:
        logger.error(f"Nominatim error: {e}")
    return None


def format_places(places: list, label: str) -> str:
    if not places:
        return f"😔 No *{label}* found within 2km. Try a different area."

    lines = [f"📍 *Nearest {label}s*\n"]
    for i, p in enumerate(places, 1):
        maps = f"https://www.openstreetmap.org/?mlat={p['lat']}&mlon={p['lng']}#map=17/{p['lat']}/{p['lng']}"
        extras = ""
        if p.get("phone"):
            extras += f"📞 {p['phone']}\n"
        if p.get("website"):
            extras += f"🌐 {p['website']}\n"
        lines.append(
            f"*{i}. {p['name']}*\n"
            f"📫 {p['address']}\n"
            f"{extras}"
            f"[🗺 Open in Maps]({maps})\n"
        )
    return "\n".join(lines)


# ── Handlers ──────────────────────────────────────────────────────────────────
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 *Welcome to LocaBot!*\n\n"
        "Find nearby fuel stations, markets, pharmacies and more.\n\n"
        "Tap a category below or type what you need:",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardMarkup(QUICK_MENU, resize_keyboard=True),
    )


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🤖 *LocaBot Help*\n\n"
        "• Tap a category from the menu\n"
        "• Or type naturally: _find fuel_, _nearest pharmacy_\n"
        "• Share your GPS location or type an address\n\n"
        "Commands: /start /help /cancel",
        parse_mode="Markdown",
    )


async def handle_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Detect category from text, then ask for location."""
    text = update.message.text.strip()
    place_type = detect_type(text)

    if not place_type:
        await update.message.reply_text(
            "🤔 Not sure what you mean. Try: _fuel_, _pharmacy_, _market_, _bank_…\n"
            "Or pick from the menu below.",
            parse_mode="Markdown",
            reply_markup=ReplyKeyboardMarkup(QUICK_MENU, resize_keyboard=True),
        )
        return WAITING_FOR_LOCATION  # stay in same state, don't break conv

    ctx.user_data["place_type"]  = place_type   # now a tuple e.g. ("amenity", "fuel")
    ctx.user_data["place_label"] = text.title()

    loc_keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📍 Share My Location", request_location=True)],
         ["✏️ Type an address instead"]],
        resize_keyboard=True,
    )
    await update.message.reply_text(
        f"Got it — searching for *{text.title()}*.\n\nShare your location 👇",
        parse_mode="Markdown",
        reply_markup=loc_keyboard,
    )
    return WAITING_FOR_LOCATION


async def handle_location(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """GPS location received — run search."""
    loc = update.message.location
    await _do_search(update, ctx, loc.latitude, loc.longitude)
    return ConversationHandler.END


async def handle_type_address(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """User wants to type an address."""
    await update.message.reply_text(
        "📝 Type your area or address:\n_(e.g. Ikeja Lagos, or Victoria Island)_",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    return WAITING_FOR_TEXT_LOCATION


async def handle_address_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Geocode the typed address then search."""
    address = update.message.text.strip()
    await update.message.reply_text("🔍 Locating that address...")

    coords = geocode(address)
    if not coords:
        await update.message.reply_text(
            "❌ Couldn't find that address. Be more specific, e.g. _Ikeja, Lagos, Nigeria_",
            parse_mode="Markdown",
        )
        return WAITING_FOR_TEXT_LOCATION

    await _do_search(update, ctx, coords["lat"], coords["lng"], label=coords["label"])
    return ConversationHandler.END


async def _do_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                     lat: float, lng: float, label: str = None):
    place_type  = ctx.user_data.get("place_type", ("amenity", "store"))
    place_label = ctx.user_data.get("place_label", "Places")
    loc_str     = label or f"{lat:.4f}, {lng:.4f}"

    await update.message.reply_text(
        f"🔎 Searching for *{place_label}* near _{loc_str}_…",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )

    try:
        places  = search_nearby(lat, lng, place_type)
        message = format_places(places, place_label)
        await update.message.reply_text(
            message, parse_mode="Markdown", disable_web_page_preview=True
        )
    except RuntimeError as e:
        await update.message.reply_text(f"⚠️ {e}")
    except Exception as e:
        logger.exception(e)
        await update.message.reply_text("❌ Something went wrong. Try /start again.")

    # Restore menu
    await update.message.reply_text(
        "🔁 Search again?",
        reply_markup=ReplyKeyboardMarkup(QUICK_MENU, resize_keyboard=True),
    )


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "❌ Cancelled.", reply_markup=ReplyKeyboardMarkup(QUICK_MENU, resize_keyboard=True)
    )
    return ConversationHandler.END


async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    logger.error(f"Error: {ctx.error}", exc_info=ctx.error)
    if isinstance(update, Update) and update.message:
        await update.message.reply_text("⚠️ Something went wrong. Try /start.")


# ── Entry point ───────────────────────────────────────────────────────────────
def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("❌ TELEGRAM_BOT_TOKEN not set in .env")

    app = ApplicationBuilder().token(token).build()

    conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text),
        ],
        states={
            WAITING_FOR_LOCATION: [
                MessageHandler(filters.LOCATION, handle_location),
                MessageHandler(filters.Regex(r"✏️ Type an address instead"), handle_type_address),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text),
            ],
            WAITING_FOR_TEXT_LOCATION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_address_text),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help",  help_cmd))
    app.add_handler(conv)
    app.add_error_handler(error_handler)

    logger.info("🤖 LocaBot is running (polling)…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
