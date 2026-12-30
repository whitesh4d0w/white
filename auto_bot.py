import sys
import os

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# Automatický přechod do venv, i když uživatel spustí skript přes systémový python3
if sys.prefix == sys.base_prefix:
    for venv_path in ["/root/gta6_shorts_bot/venv/bin/python3", "/root/minecraft_stories_bot/venv/bin/python3"]:
        if os.path.exists(venv_path):
            os.execv(venv_path, [venv_path] + sys.argv)

import warnings
warnings.filterwarnings("ignore")
import glob
import math
import json
import random
import re
import argparse
import subprocess
import time
import asyncio
import urllib.request
import urllib.parse
from datetime import datetime

from google import genai
from google.genai import types

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from whisper_engine import transcribe_and_make_subtitles
from sfx_engine import build_sfx_track
from uploader import upload_short
from video_narrator import (
    UTILITY_MODELS,
    VISION_MODELS,
    BillingExhaustedError,
    LowClipVarietyError,
    VideoNarratorError,
    create_narrated_video_sequence,
    is_model_unavailable_for_key,
    rank_models,
)
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")
BROLL_DIR = os.path.join(DOWNLOADS_DIR, "broll")
MUSIC_DIR = os.path.join(BASE_DIR, "music")
TEMP_DIR = os.path.join(BASE_DIR, "temp")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
HISTORY_FILE = os.path.join(BASE_DIR, "history.json")

for folder in [DOWNLOADS_DIR, BROLL_DIR, MUSIC_DIR, TEMP_DIR, OUTPUT_DIR]:
    os.makedirs(folder, exist_ok=True)

ENV_PATH = os.path.join(BASE_DIR, ".env")
if os.path.exists(ENV_PATH):
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k and v: os.environ.setdefault(k, v)
    except Exception: pass

import shutil, imageio_ffmpeg
FFMPEG_PATH = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()

SAFE_MUSIC_URL = "https://incompetech.com/music/royalty-free/mp3-royaltyfree/Newer%20Wave.mp3"
SAFE_MUSIC_FILE = os.path.join(MUSIC_DIR, "track_01_newer_wave.mp3")

TEXT_MODELS = [
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
]

TTS_MODELS = [
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-3.8-flash",
]

try:
    from offline_topics import OFFLINE_NEWS_TOPICS
except ImportError:
    OFFLINE_NEWS_TOPICS = [
        {
            "title": "GTA 6 Lucia Ankle Monitor Secret",
            "category": "city",
            "script": "You completely missed the real purpose behind Lucia's parole ankle monitor in GTA 6! Gameplay shows that instead of using broken bridges or military barricades like older Grand Theft Auto titles, Rockstar is using Lucia's legal tracking device as a natural map boundary. If you attempt to cross the county border into Port Gellhorn before completing the prologue, the monitor triggers an automatic three-star wanted level. Local sheriff deputies and highway patrol cruisers will immediately converge on your GPS signal with aggressive PIT maneuvers. Drop a like, subscribe for daily GTA 6 tips, and tell me: do you prefer this realistic lore barrier over closed bridges?",
            "description": "Did Rockstar hide the ultimate map barrier right on Lucia's leg? Watch to see how the parole monitor works in GTA 6! What do you think? 👇"
        }
    ]

BREAKDOWN_SCENES = [
    {
        "clip_name": "t2_clip_07_highway_police_chase.mp4",
        "title": "GTA 6 Highway PIT Maneuver AI",
        "category": "police",
        "focus": "Aggressive police tactical maneuvers, vehicle deformation, and high-speed highway traffic evasion",
        "hooks": ["Watch how aggressively this police cruiser attacks in Trailer 2!"],
        "facts": [
            "Undercover cop cruisers now execute coordinated PIT maneuvers to pin your rear bumper into highway guardrails.",
            "Civilian traffic realistically brakes and swerves to the emergency shoulder instead of ignoring high-speed police pursuits."
        ],
        "question": "Can you escape a 5-star wanted level on these highways? Let me know below!",
        "description": "Highway police chases in GTA 6 are way more aggressive than anything in GTA 5. Will you survive? 👇"
    },
    {
        "clip_name": "t2_clip_03_sports_car_drift.mp4",
        "title": "GTA 6 Next-Gen Drift Physics",
        "category": "cars",
        "focus": "Volumetric tire smoke density, asphalt rubber marks, and body roll during high-speed drift",
        "hooks": ["Look at the asphalt right under the rear tires in this GTA 6 drift!"],
        "facts": [
            "Rockstar is rendering multi-layered volumetric tire smoke that lingers in the air and reacts to car airflow.",
            "Notice how the car chassis realistically leans outward on its springs during high-speed cornering."
        ],
        "question": "What car are you drifting through Vice City first? Drop a comment below!",
        "description": "GTA 6 car handling and smoke simulation looks insane in Trailer 2. Which car are you taking out first? 👇"
    },
    {
        "clip_name": "clip_14_store_robbery.mp4",
        "title": "GTA 6 Store Robbery AI Breakdown",
        "category": "heist",
        "focus": "Store clerk panic button reach and dynamic dual-protagonist cover coordination",
        "hooks": ["Stop scrolling and look at what the store clerk does in this GTA 6 clip!"],
        "facts": [
            "Notice how the clerk actively reaches under the register for a silent panic button while raising his hands.",
            "Lucia dynamically covers the door while Jason bags the cash, proving dynamic dual-protagonist AI coordination during crimes."
        ],
        "question": "What is the very first store you are robbing in Vice City? Comment down below!",
        "description": "The dynamic robbery mechanics in GTA 6 are way deeper than GTA 5. Did you notice the clerk reaching? 👇"
    },
    {
        "clip_name": "clip_05_everglades_airboat.mp4",
        "title": "GTA 6 Everglades Wildlife Secret",
        "category": "water",
        "focus": "Stalking alligator ambush reaction and dynamic propeller wake bending swamp reeds",
        "hooks": ["Watch the water on the left side of this GTA 6 swamp clip very carefully!"],
        "facts": [
            "An alligator actually stalks the airboat and ducks beneath the surface right before the propeller wake hits.",
            "Rockstar built independent water wake physics that dynamically bend swamp reeds and displace lily pads as you speed through."
        ],
        "question": "Are you exploring the Everglades or sticking to Vice City streets? Let me know!",
        "description": "Rockstar's swamp simulation and predator AI in GTA 6 is terrifying. Did you spot the gator? 👇"
    },
    {
        "clip_name": "t2_clip_14_shootout_gas_station.mp4",
        "title": "GTA 6 Dynamic Destruction Physics",
        "category": "heist",
        "focus": "Concrete pillar chipping, dynamic glass shattering, and volumetric particle sparks under gunfire",
        "hooks": ["Stop scrolling and look at the cover destruction in this GTA 6 shootout!"],
        "facts": [
            "Bullet impacts actually chip off volumetric chunks of concrete cover, slowly exposing Lucia to incoming fire.",
            "Gas station safety glass shatters in thousands of independent physics-based shards that litter the ground."
        ],
        "question": "Do you love fully destructible cover in open-world shooters? Comment down below!",
        "description": "Rockstar added procedural destruction to shootout environments in GTA 6. Thoughts on destructible cover? 👇"
    },
    {
        "clip_name": "ext_clip_02_car_customization.mp4",
        "title": "GTA 6 Supercar Customization Details",
        "category": "cars",
        "focus": "Deep metallic paint shaders, body kit modifications, and engine bay inspection in auto shop",
        "hooks": ["Look at the dynamic lighting on this supercar body kit in GTA 6!"],
        "facts": [
            "Rockstar modeled multi-layered automotive clear coats that reflect garage fluorescent tubes with pin-point accuracy.",
            "Every single aftermarket bumper, spoiler, and exhaust pipe physically alters vehicle aerodynamics and downforce."
        ],
        "question": "Are you building a clean sleeper or an aggressive widebody drift machine? Tell me below!",
        "description": "Car customization in GTA 6 reaches racing simulator levels of detail. What is your dream build? 👇"
    },
    {
        "clip_name": "ext_clip_05_dynamic_storm_surge.mp4",
        "title": "GTA 6 Hurricane Storm Surge Physics",
        "category": "water",
        "focus": "Dynamic ocean waves crashing onto coastal roads and real-time wind bending palm trees",
        "hooks": ["Look at how the ocean violently floods Ocean Drive in this hurricane scene!"],
        "facts": [
            "Rockstar's new fluid simulation allows tidal surges to physically sweep over seawalls and submerge coastal streets.",
            "Violent gusts of wind physically bend palm trees and send debris flying with realistic mass and drag."
        ],
        "question": "Would you brave a category-5 hurricane in Vice City? Comment below!",
        "description": "Real-time hurricane weather simulation in GTA 6 is mindblowing. Did you spot the storm surge? 👇"
    },
    {
        "clip_name": "ext_clip_04_gun_shop_inspection.mp4",
        "title": "GTA 6 Ammu-Nation Weapon Realism",
        "category": "heist",
        "focus": "Detailed modular weapon attachments, holographic sight reflections, and physical gun inspection",
        "hooks": ["Look closely at the weapon inspection counter inside Ammu-Nation!"],
        "facts": [
            "Every modular gun attachment, from tactical suppressors to holographic sights, has independent physical reflections.",
            "Weapons show realistic mechanical wear, barrel heat distortion, and tactical reload animations."
        ],
        "question": "What is the first weapon you are buying in GTA 6? Tell me in the comments!",
        "description": "Ammu-Nation weapon realism and modular customization in GTA 6. What loadout are you running? 👇"
    },
    {
        "clip_name": "clip_07_ocean_drive_neon.mp4",
        "title": "GTA 6 Ocean Drive Ray-Tracing Secret",
        "category": "city",
        "focus": "Ray-traced curb puddle reflections and dynamic multi-colored pedestrian shadows",
        "hooks": ["You completely missed this insane lighting detail on Ocean Drive in GTA 6!"],
        "facts": [
            "Look right at the water puddles along the curb: every neon hotel sign is reflecting dynamically with accurate surface ripples.",
            "Every NPC on the sidewalk casts multiple distinct colored shadows depending on how many neon lights illuminate them."
        ],
        "question": "Is GTA 6 visually the biggest generational leap in gaming history? Let me know!",
        "description": "Vice City's neon night lighting shows off Rockstar's brand new ray-tracing engine. Did you spot the puddle reflections? 👇"
    },
    {
        "clip_name": "ext_clip_01_mall_interior.mp4",
        "title": "GTA 6 Enterable Mall Details",
        "category": "city",
        "focus": "Reflective polished marble floors, working escalators, and dozens of fully decorated storefronts",
        "hooks": ["Vice City shopping malls are 100% enterable in GTA 6!"],
        "facts": [
            "Every store window has fully rendered merchandise shelves with physical collision models.",
            "NPCs actively carry shopping bags, ride moving escalators, and react dynamically if a fire alarm gets pulled."
        ],
        "question": "Which store are you looting first in this luxury mall? Let me know below!",
        "description": "GTA 6 enterable interiors look more alive than any open-world game before. Did you spot the working escalators? 👇"
    },
    {
        "clip_name": "t2_clip_15_armored_truck_escape.mp4",
        "title": "GTA 6 Armored Van Barricade Ram",
        "category": "police",
        "focus": "Heavy armored vehicle ramming through police squad cars with realistic metal crumpling",
        "hooks": ["Watch the physics when this armored van smashes through the police roadblock!"],
        "facts": [
            "Rockstar's upgraded soft-body physics engine accurately crunches cruiser hoods and sends wheel rims flying on impact.",
            "Officers dynamically dive out of the way behind concrete barriers before the armored vehicle hits."
        ],
        "question": "Can any police roadblock stop an armored van in GTA 6? Drop your thoughts below!",
        "description": "Police roadblocks and vehicle collision deformation in GTA 6 Trailer 2. Did you see the squad car crunch? 👇"
    },
    {
        "clip_name": "clip_01_lucia_prison.mp4",
        "title": "GTA 6 Lucia Prison Opening Breakdown",
        "category": "city",
        "focus": "Volumetric sunbeams through barred window, facial skin pores, and depth-of-field realism",
        "hooks": ["Look closely at Lucia's face in the very first scene of GTA 6!"],
        "facts": [
            "Notice how the sunlight realistically illuminates individual facial hairs and micro-blemishes on her skin.",
            "The background guard tower blurs out with authentic physical camera depth-of-field, showing off Rockstar's brand new rendering engine."
        ],
        "question": "Is this the most realistic character model in gaming history? Tell me below!",
        "description": "Breaking down the incredible lighting and skin shaders in Lucia's prison scene from GTA 6 Trailer 1. Did you notice this detail? 👇"
    }
]

CURATED_CLIPS = {
    # WATER & NATURE (Hurricanes, Floods, Swamps, Airboats, Oceans, Beaches)
    "ext_clip_05_dynamic_storm_surge.mp4": "water",
    "ext_clip_08_beach_crowd_ai.mp4": "water",
    "ext_clip_09_airboat_swamp_drift.mp4": "water",
    "ext_clip_16_yacht_party_water.mp4": "water",
    "ext_clip_19_swamp_wildlife.mp4": "water",
    "clip_01_ocean_speedboats.mp4": "water",
    "clip_02_beach_drones.mp4": "water",
    "clip_05_everglades_airboat.mp4": "water",
    "t2_clip_08_swamp_hovercraft.mp4": "water",
    "clip_09_thrillbilly_mud.mp4": "water",
    # POLICE & PURSUITS (Chases, Sirens, Cruisers, Choppers, Barricades)
    "clip_11_police_sirens.mp4": "police",
    "t2_clip_07_highway_police_chase.mp4": "police",
    "t2_clip_12_helicopter_spotlight.mp4": "police",
    "t2_clip_15_armored_truck_escape.mp4": "police",
    "ext_clip_06_police_helicopter_search.mp4": "police",
    "ext_clip_15_police_spike_strip.mp4": "police",
    # CARS & DRIVING (Tuning, Drifting, Highway Speeding, Supercars, Bikes)
    "clip_08_lowriders_meet.mp4": "cars",
    "clip_10_dirtbikes_gang.mp4": "cars",
    "clip_13_convertible_cruise.mp4": "cars",
    "t2_clip_03_sports_car_drift.mp4": "cars",
    "t2_clip_10_dirt_track_buggy.mp4": "cars",
    "t2_clip_11_motorcycle_escape.mp4": "cars",
    "ext_clip_02_car_customization.mp4": "cars",
    "ext_clip_11_jason_highway_cruise.mp4": "cars",
    "ext_clip_14_speeding_convertible.mp4": "cars",
    "ext_clip_20_sunset_bridge_traffic.mp4": "cars",
    # HEIST & WEAPONS (Robberies, Ammu-Nation, Bank Vaults, Shootouts)
    "clip_14_store_robbery.mp4": "heist",
    "t2_clip_05_heist_prep_weapons.mp4": "heist",
    "t2_clip_06_bank_vault_breach.mp4": "heist",
    "t2_clip_14_shootout_gas_station.mp4": "heist",
    "ext_clip_04_gun_shop_inspection.mp4": "heist",
    "ext_clip_12_gas_station_clerk.mp4": "heist",
    "ext_clip_18_convenience_store_loot.mp4": "heist",
    # CITY & ATMOSPHERE (Vice City Skyline, Neon Lights, Malls, Nightclubs, NPCs)
    "clip_03_flamingos_highway.mp4": "city",
    "clip_04_bridge_to_city.mp4": "city",
    "clip_06_rooftop_pool.mp4": "city",
    "clip_07_ocean_drive_neon.mp4": "city",
    "clip_12_nightclub_party.mp4": "city",
    "t2_clip_01_jason_lucia_intro.mp4": "city",
    "t2_clip_02_vice_city_skyline.mp4": "city",
    "t2_clip_04_port_gellhorn_docks.mp4": "city",
    "t2_clip_09_strip_club_neon.mp4": "city",
    "t2_clip_13_luxury_mansion_pool.mp4": "city",
    "t2_clip_16_lucia_jason_climax.mp4": "city",
    "ext_clip_01_mall_interior.mp4": "city",
    "ext_clip_03_tennis_physics.mp4": "city",
    "ext_clip_07_night_neon_traffic.mp4": "city",
    "ext_clip_10_lucia_motel_cutscene.mp4": "city",
    "ext_clip_13_club_volumetric_fog.mp4": "city",
    "ext_clip_17_pedestrian_reaction.mp4": "city",
}

def classify_clip(filename: str) -> str:
    fn = filename.lower()
    base = os.path.basename(fn)
    if base in CURATED_CLIPS:
        return CURATED_CLIPS[base]
    if base.startswith("water_"): return 'water'
    if base.startswith("police_"): return 'police'
    if base.startswith("cars_"): return 'cars'
    if base.startswith("heist_"): return 'heist'
    if base.startswith("city_"): return 'city'
    if fn.startswith("action_gameplay_"):
        return 'gameplay'
    if any(k in fn for k in ['police', 'cop', 'pursuit', 'chase', 'spike', 'sirens', 'spotlight', 'search', 'armored', 'pit']):
        return 'police'
    if any(k in fn for k in ['robbery', 'vault', 'heist', 'weapons', 'shootout', 'loot', 'gun', 'gas_station', 'destruction', 'cover']):
        return 'heist'
    if any(k in fn for k in ['water', 'boat', 'airboat', 'hovercraft', 'swamp', 'everglades', 'beach', 'wave', 'storm', 'yacht', 'ocean', 'flamingos', 'mud', 'wildlife', 'hurricane', 'flood']):
        return 'water'
    if any(k in fn for k in ['car', 'drift', 'drive', 'cruise', 'customization', 'speeding', 'convertible', 'dirtbikes', 'motorcycle', 'buggy', 'lowriders', 'cockpit', 'traffic']):
        return 'cars'
    if any(k in fn for k in ['city', 'ocean_drive', 'skyline', 'mall', 'neon', 'club', 'party', 'mansion', 'street', 'pedestrian', 'motel', 'prison', 'rooftop', 'bridge', 'tennis', 'docks', 'intro', 'climax']):
        return 'city'
    return 'gameplay'

def _clip_info(path: str) -> dict:
    try:
        from clip_index import load_index
        if not hasattr(_clip_info, "_idx"):
            _clip_info._idx = load_index(BROLL_DIR)
        return _clip_info._idx.get(os.path.basename(path), {})
    except Exception:
        return {}


def _crop_prefix(path: str) -> str:
    """Bottom crop for clips with burned-in dialogue subtitles (same as the Video-First renderer)."""
    info = _clip_info(path)
    if not info.get("has_subtitles"):
        return ""
    from video_narrator import sub_crop_filter
    return sub_crop_filter(info.get("sub_crop"))


def get_category_clips(category: str, exclude_clip: str = None) -> list:
    all_brolls = sorted(glob.glob(os.path.join(BROLL_DIR, "*.mp4")))
    if not all_brolls:
        return []
    # Same rules as the Video-First path: the clip index decides (no cutscenes, no uncroppable subtitles);
    # the filename prefix is only a fallback for clips that were never indexed.
    try:
        from clip_index import usable
    except Exception:
        usable = lambda info: True
    indexed = [c for c in all_brolls if _clip_info(c)]
    if indexed:
        all_brolls = [c for c in indexed if usable(_clip_info(c))]

    clean_cat = (category or "city").lower()

    def _cat(c: str) -> str:
        return _clip_info(c).get("category") or classify_clip(os.path.basename(c))

    matched = [c for c in all_brolls if _cat(c) == clean_cat and os.path.getsize(c) > 50000]

    if exclude_clip:
        ex_base = os.path.basename(exclude_clip)
        matched = [c for c in matched if os.path.basename(c) != ex_base]

    # POKUD MÁME SHODNÉ KLIPY DANÉ KATEGORIE, POUŽIJEME VÝHRADNĚ JE! ŽÁDNÉ PŘIMÍCHÁVÁNÍ GENERIC GAMEPLAY!
    if matched:
        return matched

    # Pouze v nouzovém případě (0 klipů pro kategorii na disku):
    print(f"⚠️ VAROVÁNÍ: Pro kategorii '{clean_cat.upper()}' nebyl v {BROLL_DIR} nalezen žádný klip!")
    city_curated = [c for c in all_brolls if _cat(c) == "city" and not os.path.basename(c).startswith("action_gameplay_")]
    return city_curated if city_curated else all_brolls

def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f: return json.load(f)
        except Exception: pass
    return []

def save_to_history(title, script, category: str = None, used_clips: list = None, mode: str = None, **extra):
    """extra: video_id, topic, angle, topic_source, hook_text, hook_line, duration (used by analytics_engine)."""
    hist = load_history()
    entry = {"time": int(time.time()), "title": title, "script": script[:80]}
    for k, val in extra.items():
        if val not in (None, "", []):
            entry[k] = val
    if category:
        entry["category"] = category
    if used_clips:
        entry["used_clips"] = list(used_clips)
    if mode:
        entry["mode"] = mode
    hist.append(entry)
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f: json.dump(hist[-300:], f, indent=2)
    except Exception: pass

def get_offline_news_topic(history_titles):
    available = [t for t in OFFLINE_NEWS_TOPICS if t["title"] not in history_titles]
    if not available: available = OFFLINE_NEWS_TOPICS

    # Preferujeme témata, pro jejichž kategorii máme ověřené B-Roll klipy na disku
    broll_files = glob.glob(os.path.join(BROLL_DIR, "*.mp4"))
    avail_cats = set(classify_clip(os.path.basename(f)) for f in broll_files if os.path.getsize(f) > 50000 and classify_clip(os.path.basename(f)) != 'gameplay')
    matched = [t for t in available if t.get("category") in avail_cats]
    choice = random.choice(matched if matched else available)

    if "script" in choice:
        script = choice["script"]
    else:
        cta = random.choice([
            "Drop a like, subscribe for daily GTA 6 tips, and tell me:",
            "Hit subscribe for more GTA 6 tips, and let me know below:",
            "Subscribe for daily GTA 6 secrets, and tell me in the comments:"
        ])
        script = f"{random.choice(choice['hooks'])} {' '.join(choice['facts'])} {cta} {choice['question']}"
    return {"title": choice["title"], "category": choice["category"], "script": script, "description": choice.get("description"), "mode": "news"}

def get_offline_breakdown_topic(history_titles):
    available = [t for t in BREAKDOWN_SCENES if t["title"] not in history_titles]
    if not available: available = BREAKDOWN_SCENES
    choice = random.choice(available)
    cta = random.choice([
        "Drop a like, subscribe for daily GTA 6 breakdowns, and tell me:",
        "Hit subscribe for more hidden details, and let me know below:",
        "Subscribe for daily GTA 6 tips, and tell me in the comments:"
    ])
    script = f"{random.choice(choice['hooks'])} {' '.join(choice['facts'])} {cta} {choice['question']}"
    return {
        "title": choice["title"],
        "category": choice["category"],
        "script": script,
        "description": choice.get("description"),
        "clip_name": choice.get("clip_name"),
        "mode": "breakdown"
    }

def get_available_text_models(client: genai.Client) -> list:
    discovered = []
    try:
        for m in client.models.list():
            m_id = m.name.replace("models/", "")
            actions = getattr(m, "supported_actions", [])
            if "generateContent" in actions or hasattr(m, "input_token_limit"):
                if "tts" not in m_id.lower() and "embed" not in m_id.lower() and "imagen" not in m_id.lower():
                    discovered.append(m_id)
    except Exception: pass

    # Only the Vision scriptwriter gets Carbon; every other text job starts at Hydrogen.
    return rank_models(discovered, UTILITY_MODELS)

def generate_scene_breakdown_script(client: genai.Client, scene_item: dict) -> dict:
    cat = scene_item.get("category", "city")
    prompt = f"""You are an elite gaming creator doing an in-depth, viral breakdown of a SPECIFIC scene in GTA 6.
The video shows this exact visual on screen: {scene_item['focus']} (Clip: {scene_item['clip_name']}).

CRITICAL VISUAL SYNCHRONIZATION RULE:
The video footage playing on screen will ONLY display gameplay clips of {cat.upper()} ({scene_item['focus']}).
Your script MUST guide the viewer's eyes directly to what is happening on screen in this scene!
Use phrases like: 'Watch this clip very closely...', 'Notice how...', 'Look right at the...', 'If you look at the background...'.

PROVEN VIRAL TITLE FORMULAS (use ONE):
- "GTA 6's New [Core System] Changes Everything!" (BEST performer — use for broad systems)
- "[Vice City / GTA 6]'s [Feature] Is Next Level!" (second-best)
- "GTA 6 [Broad Topic] [Strong Verb]"
NEVER use hyperbolic fear endings like "Breaks Every Rule!", "Pure Nightmare Fuel", "Will Terrify You!", "Is Unhinged!". These get 0 views.
Focus on BROAD core gameplay systems, not micro-details.

STRICT RULES:
1. Category must be: '{cat}'.
2. Length: exactly 90-115 words (approx 35-45 seconds speaking time).
3. Structure: 1 contrarian/FOMO or visual-directive opening hook, 2-3 technical/gameplay observations pointing directly to the on-screen action, and 1 closing question smoothly combined with a quick CTA.
4. No hashtags, no stage directions.

Output ONLY valid JSON:
{{
  "title": "{scene_item['title']}",
  "category": "{cat}",
  "script": "The 90-115 word breakdown script...",
  "description": "{scene_item['description']}"
}}"""

    models = get_available_text_models(client)
    MAX_ATTEMPTS = 5
    print(f"🔍 Nalezeno {len(models)} textových modelů pro breakdown. Zahajuji generování (až {MAX_ATTEMPTS} pokusů na model, timeout: 300s)...")

    for model_name in models:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            t0 = time.time()
            attempt_str = f" (pokus {attempt}/{MAX_ATTEMPTS})" if MAX_ATTEMPTS > 1 else ""
            print(f"Zkouším Gemini model: {model_name}{attempt_str}...")
            try:
                res = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.9,
                        thinking_config=types.ThinkingConfig(thinking_level="LOW") if model_name.lower().startswith("gemini-4") else None,
                        http_options=types.HttpOptions(timeout=300000)
                    )
                )
                raw = res.text.strip()
                if raw.startswith("```"):
                    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
                    raw = re.sub(r"\n?```$", "", raw).strip()
                data = json.loads(raw)
                data["clip_name"] = scene_item["clip_name"]
                data["category"] = cat
                data["mode"] = "breakdown"
                print(f"-> Breakdown scénář úspěšně vytvořen ({model_name}) za {time.time() - t0:.1f}s!")
                return data
            except Exception as e:
                err = str(e)
                if is_model_unavailable_for_key(err):
                    break
                elif "503" in err or "UNAVAILABLE" in err:
                    print(f"   Model {model_name} je dočasně přetížen (503), čekám 15s... (pokus {attempt}/{MAX_ATTEMPTS})")
                    time.sleep(15)
                elif "429" in err or "RESOURCE_EXHAUSTED" in err:
                    print(f"   Model {model_name} vyčerpal limit (429), čekám 5s... (pokus {attempt}/{MAX_ATTEMPTS})")
                    time.sleep(5)
                elif "504" in err or "DEADLINE" in err:
                    print(f"   Model {model_name} nestihl odpovědět včas (timeout 300s)... (pokus {attempt}/{MAX_ATTEMPTS})")
                    time.sleep(3)
                else:
                    print(f"   Model {model_name} chyba: {err[:60]} (pokus {attempt}/{MAX_ATTEMPTS})")
                    if attempt < MAX_ATTEMPTS:
                        time.sleep(2)

    print(f"-> Všechny textové modely vyčerpány, aktivuji offline breakdown scénář...")
    return get_offline_breakdown_topic(load_history())

def generate_100pct_unique_script(client: genai.Client) -> dict:
    history = load_history()
    past_titles = [h.get("title", "") for h in history[-15:]]
    past_str = ", ".join(f'"{t}"' for t in past_titles) if past_titles else "None"

    # Zjistit, pro které kategorie máme reálně klipy na disku (vyjma generic gameplay)
    all_cats = ["cars", "police", "water", "heist", "city"]
    broll_files = glob.glob(os.path.join(BROLL_DIR, "*.mp4"))
    available_cats = list(set(
        classify_clip(os.path.basename(f)) for f in broll_files
        if os.path.getsize(f) > 50000 and classify_clip(os.path.basename(f)) in all_cats
    ))
    candidate_cats = [c for c in all_cats if c in available_cats] or all_cats

    category = random.choice(candidate_cats)

    category_prompts = {
        "cars": "revolutionary new driving physics, complete vehicle customization overhauls, next-gen car handling that changes everything, or insane drift mechanics redesign.",
        "police": "brutal new tactical police pursuit AI that changes everything, completely redesigned wanted level systems, or next-gen law enforcement coordination.",
        "water": "next-level ocean and weather simulation, completely redesigned hurricane physics, or revolutionary Everglades wildlife AI ecosystem.",
        "heist": "completely new dual-protagonist heist mechanics that change everything, revolutionary weapon system overhauls, or next-gen destructible cover physics.",
        "city": "Vice City's living world at a next level, completely redesigned enterable interiors with unprecedented detail, or revolutionary 24-hour NPC simulation systems."
    }
    cat_focus = category_prompts.get(category, "cutting-edge open-world mechanics")

    prompt = f"""You are an elite, viral gaming creator covering GTA 6 for YouTube Shorts.
Write a 35-45 second script (90-115 words) AND a punchy YouTube teaser description.

TARGET CATEGORY: "{category.upper()}"
Topic focus: {cat_focus}

CRITICAL VISUAL SYNCHRONIZATION RULE:
The video footage playing on screen will ONLY display gameplay clips of {category.upper()}.
Your script MUST be 100% focused on {category}. Every detail, mechanic, and observation must directly describe this visual topic!

PROVEN VIRAL TITLE FORMULAS (use ONE):
- "GTA 6's New [Core System] Changes Everything!" (BEST performer)
- "[Vice City / GTA 6]'s [Feature] Is Next Level!" (second-best)
- "GTA 6 [Broad Topic] [Strong Verb]" (e.g., "GTA 6 Physics Rewrite The Rules")
NEVER use hyperbolic fear endings like "Breaks Every Rule!", "Pure Nightmare Fuel", "Will Terrify You!", "Will Blow Your Mind!", "Is Unhinged!". These get 0 views.
Focus on BROAD CORE GAMEPLAY PILLARS, not micro-details (ankle monitors, single lighting effects, beach NPC density).

HOOK STYLE (sentence 1): Use a contrarian/FOMO hook (e.g., "Rockstar just killed the classic weapon wheel and nobody noticed...") or a visual-directive hook (e.g., "Watch this clip very closely because Rockstar just redefined..."). These outperform generic hooks by 3-10x.

STRICT RULES:
1. Do NOT cover or repeat any of these past topics: [{past_str}].
2. Length: exactly 90-115 words (approx 35-45 seconds speaking time).
3. Structure: 1 contrarian/FOMO or visual-directive hook, 2-3 fascinating gameplay/technical facts with deep detail, and 1 closing question smoothly combined with a quick CTA (e.g., 'Drop a like, subscribe for daily GTA 6 tips, and tell me: [question]').
4. Category key in JSON must be '{category}'.
5. No hashtags, no stage directions.

Output ONLY valid JSON with keys:
{{
  "title": "Viral title under 55 chars (use proven formula above!)",
  "category": "{category}",
  "script": "A 90-115 word engaging script...",
  "description": "1-2 sentence teaser with a discussion question. Example: 'Will you be planning heavy heists with a partner in GTA 6?'. DO NOT repeat the script!"
}}"""

    models = get_available_text_models(client)
    MAX_ATTEMPTS = 5
    print(f"🔍 Nalezeno {len(models)} textových modelů. Zahajuji generování pro kategorii '{category.upper()}' (až {MAX_ATTEMPTS} pokusů na model, timeout: 300s)...")

    for model_name in models:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            t0 = time.time()
            attempt_str = f" (pokus {attempt}/{MAX_ATTEMPTS})" if MAX_ATTEMPTS > 1 else ""
            print(f"Zkouším Gemini textový model: {model_name}{attempt_str}...")
            try:
                res = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=1.0,
                        thinking_config=types.ThinkingConfig(thinking_level="LOW") if model_name.lower().startswith("gemini-4") else None,
                        http_options=types.HttpOptions(timeout=300000)
                    )
                )
                raw_text = res.text.strip()
                if raw_text.startswith("```"):
                    raw_text = re.sub(r"^```[a-zA-Z]*\n?", "", raw_text)
                    raw_text = re.sub(r"\n?```$", "", raw_text).strip()
                data = json.loads(raw_text)
                data["category"] = category
                data["mode"] = "news"
                print(f"-> Scénář pro kategorii '{category.upper()}' úspěšně vytvořen modelem {model_name} za {time.time() - t0:.1f}s!")
                return data
            except Exception as e:
                err = str(e)
                if is_model_unavailable_for_key(err):
                    break
                elif "503" in err or "UNAVAILABLE" in err:
                    print(f"   Model {model_name} je dočasně přetížen (503), čekám 15s... (pokus {attempt}/{MAX_ATTEMPTS})")
                    time.sleep(15)
                elif "429" in err or "RESOURCE_EXHAUSTED" in err:
                    print(f"   Model {model_name} vyčerpal limit (429), čekám 5s... (pokus {attempt}/{MAX_ATTEMPTS})")
                    time.sleep(5)
                elif "504" in err or "DEADLINE" in err:
                    print(f"   Model {model_name} nestihl odpovědět včas (timeout 300s)... (pokus {attempt}/{MAX_ATTEMPTS})")
                    time.sleep(3)
                else:
                    print(f"   Model {model_name} chyba: {err[:60]} (pokus {attempt}/{MAX_ATTEMPTS})")
                    if attempt < MAX_ATTEMPTS:
                        time.sleep(2)

    print(f"-> Všechny textové modely vyčerpány, aktivuji offline generátor...")
    return get_offline_news_topic(past_titles)

def generate_voiceover_edge_fallback(text: str, output_audio_path: str):
    try:
        import edge_tts
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "edge-tts", "-q"])
        import edge_tts

    async def _run():
        communicate = edge_tts.Communicate(text, "en-US-AndrewNeural", rate="+3%")
        await communicate.save(output_audio_path)

    last_err = None
    for attempt in (1, 2):
        try:
            asyncio.run(_run())
            return
        except Exception as e:
            last_err = e
            print(f"⚠️ Edge-TTS pokus {attempt} selhal: {type(e).__name__}: {str(e)[:120]}")
            time.sleep(2.0 * attempt)
    # CLI from the same venv (cron's PATH has no venv/bin)
    edge_cli = os.path.join(os.path.dirname(sys.executable), "edge-tts")
    cmd = [edge_cli if os.path.exists(edge_cli) else "edge-tts", "--voice", "en-US-AndrewNeural",
           "--text", text, "--write-media", output_audio_path]
    subprocess.run(cmd, check=True, timeout=120)

def generate_voiceover(text: str, output_audio: str, output_ass: str, voice: str = "Orion", api_key: str = None, header_title: str = None) -> float:
    key = os.environ.get("GEMINI_API_KEY") if api_key is None else api_key  # "" = Edge-TTS only (free)
    audio_bytes = None
    used_model = None

    if key:
        from gemini_client import make_client
        client = make_client(key, http_options=types.HttpOptions(api_version="v1alpha", timeout=180000))
        MAX_TTS_ATTEMPTS = 5
        for model_name in TTS_MODELS:
            for attempt in range(1, MAX_TTS_ATTEMPTS + 1):
                attempt_str = f" (pokus {attempt}/{MAX_TTS_ATTEMPTS})" if MAX_TTS_ATTEMPTS > 1 else ""
                print(f"Zkouším Gemini TTS: {model_name}{attempt_str} (Hlas: {voice}, timeout: 180s)...")
                t0 = time.time()
                try:
                    res = client.models.generate_content(
                        model=model_name,
                        contents=text,
                        config=types.GenerateContentConfig(
                            response_modalities=["AUDIO"],
                            speech_config=types.SpeechConfig(
                                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
                            ),
                            http_options=types.HttpOptions(timeout=180000)
                        )
                    )
                    if res and res.candidates:
                        for candidate in res.candidates:
                            for part in candidate.content.parts:
                                if part.inline_data and part.inline_data.data:
                                    audio_bytes = part.inline_data.data
                                    used_model = model_name
                                    break
                    if audio_bytes:
                        print(f"-> Hlas {voice} úspěšně vygenerován přes {model_name} za {time.time() - t0:.1f}s!")
                        break
                except Exception as e:
                    err = str(e)
                    if is_model_unavailable_for_key(err):
                        break
                    elif "503" in err or "UNAVAILABLE" in err:
                        print(f"   Model {model_name} dočasně přetížen (503), čekám 15s... (pokus {attempt}/{MAX_TTS_ATTEMPTS})")
                        time.sleep(15)
                    elif "429" in err or "RESOURCE_EXHAUSTED" in err:
                        print(f"   Model {model_name} vyčerpal limit (429), čekám 5s... (pokus {attempt}/{MAX_TTS_ATTEMPTS})")
                        time.sleep(5)
                    elif "504" in err or "DEADLINE" in err:
                        print(f"   Model {model_name} nestihl odpovědět včas (timeout 180s)... (pokus {attempt}/{MAX_TTS_ATTEMPTS})")
                        time.sleep(3)
                    else:
                        print(f"   Model {model_name} nedostupný ({err[:70]}).")
                        if attempt < MAX_TTS_ATTEMPTS:
                            time.sleep(2)
            if audio_bytes:
                break

    if not audio_bytes:
        print("-> Vsechny Gemini TTS modely vycerpany, prepinam na prirozeny Edge-TTS (Andrew)...")
        generate_voiceover_edge_fallback(text, output_audio)
    else:
        with open(output_audio, "wb") as f:
            f.write(audio_bytes)

    # Titulky přes Whisper na lokálním CPU
    print("-> Generuji kinetické karaoke titulky a horní badge...")
    dur = transcribe_and_make_subtitles(output_audio, output_ass, header_title=header_title)
    return dur

def get_media_duration(file_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return float(res.stdout.strip())
    except Exception:
        return 0.0

# Kevin MacLeod (incompetech.com), CC BY 4.0: credit per track in the description (uploader.upload_short music=).
# One track on all 55 videos (until 2026-12-21) made every Short sound identical -> rotate.
MUSIC_TRACKS = [
    ("track_01_newer_wave.mp3", "Newer Wave"),
    ("track_02_equatorial.mp3", "Equatorial Complex"),
    ("track_03_kick_shock.mp3", "Kick Shock"),
    ("track_04_hackbeat.mp3", "Hackbeat"),
    ("track_05_volatile_reaction.mp3", "Volatile Reaction"),
    ("track_06_movement_proposition.mp3", "Movement Proposition"),
    ("track_07_funkorama.mp3", "Funkorama"),
    ("track_08_rhinoceros.mp3", "Rhinoceros"),
]
LAST_MUSIC_NAME = None  # track of the last ensure_safe_bg_music() call -> sidecar meta + description credit


def _music_file(fname: str, name: str):
    path = os.path.join(MUSIC_DIR, fname)
    if os.path.exists(path) and os.path.getsize(path) > 50000:
        return path
    url = "https://incompetech.com/music/royalty-free/mp3-royaltyfree/" + urllib.parse.quote(name) + ".mp3"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as resp, open(path + ".part", "wb") as f:
            f.write(resp.read())
        if os.path.getsize(path + ".part") > 50000:
            os.replace(path + ".part", path)  # a killed download never looks like a finished track
            return path
    except Exception as e:
        print(f"Varování: skladbu {name} se nepodařilo stáhnout ({e}).")
    return None


def ensure_safe_bg_music() -> str:
    """Random CC BY track (not the same as the previous render in this process); sets LAST_MUSIC_NAME."""
    global LAST_MUSIC_NAME
    tracks = [t for t in MUSIC_TRACKS if t[1] != LAST_MUSIC_NAME] or list(MUSIC_TRACKS)
    random.shuffle(tracks)
    for fname, name in tracks:
        path = _music_file(fname, name)
        if path:
            LAST_MUSIC_NAME = name
            print(f"🎵 Hudba: {name} (Kevin MacLeod, CC BY)")
            return path
    print("Varování: žádná hudba k dispozici.")
    LAST_MUSIC_NAME = None
    return None


def _two_pass_render(video_inputs: list, v_filter: str, voice: str, sfx: str, music: str, dur: float,
                     output_path: str, label: str) -> bool:
    """
    Legacy renders in two simple ffmpeg runs: (1) video only (cuts + subtitles), (2) audio mix muxed onto it.
    Every clip chain also has fps=30: mixed 30/60 fps sources froze the concat timestamps and ffmpeg duplicated
    frames forever (66k frames, out_time 0.07 s).
    One big graph with ~14 video inputs + looped music + amix starved the audio inputs in ffmpeg 4.4: the video
    was written, the audio never read, ffmpeg spun at 300 % CPU forever and left an mp4 without a moov atom
    (Dec 2026 dry run). Both runs have a timeout.
    """
    tmp_video = output_path + ".video.mp4"
    try:
        r1 = subprocess.run([FFMPEG_PATH, "-y", "-nostdin", *video_inputs, "-filter_complex", v_filter,
                             "-map", "[vout]", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                             "-t", f"{dur + 0.3:.3f}", tmp_video], capture_output=True, text=True, timeout=600)
        if r1.returncode != 0 or not os.path.exists(tmp_video):
            print(f"FFmpeg {label} (video) selhal! Stderr:\n{r1.stderr[-600:]}")
            return False
        a_inputs = ["-i", tmp_video, "-i", voice, "-i", sfx]
        if music and os.path.exists(music):
            a_inputs += ["-stream_loop", "-1", "-i", music]
            a_filter = ("[3:a]volume=0.07[bg];[1:a]volume=1.0[voice];[2:a]volume=0.85[sfx];"
                        "[voice][bg][sfx]amix=inputs=3:duration=first:dropout_transition=2[aout]")
        else:
            a_filter = "[1:a]volume=1.0[voice];[2:a]volume=0.85[sfx];[voice][sfx]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        r2 = subprocess.run([FFMPEG_PATH, "-y", "-nostdin", *a_inputs, "-filter_complex", a_filter,
                             "-map", "0:v", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                             "-t", f"{dur + 0.3:.3f}", "-movflags", "+faststart", output_path],
                            capture_output=True, text=True, timeout=300)
        if r2.returncode != 0:
            print(f"FFmpeg {label} (audio) selhal! Stderr:\n{r2.stderr[-600:]}")
            return False
        return True
    except subprocess.TimeoutExpired:
        print(f"FFmpeg {label} prekrocil casovy limit - render zrusen.")
        return False
    finally:
        try:
            os.remove(tmp_video)
        except OSError:
            pass


def render_multicut_video(audio_path: str, ass_path: str, output_path: str, target_dur: float, category: str = "city") -> bool:
    category_clips = get_category_clips(category)
    if not category_clips:
        print(f"CHYBA: Ve složce {BROLL_DIR} nejsou žádné B-Roll klipy!")
        return False

    print(f"-> MULTICUT: Vybráno {len(category_clips)} tematických klipů pro kategorii '{category.upper()}'.")
    bg_music = ensure_safe_bg_music()

    # Rychlejší tempo střihu (2.8s) pro špičkovou retenci
    clip_len = 2.8
    num_clips_needed = math.ceil(target_dur / clip_len)
    shuffled = list(category_clips)
    random.shuffle(shuffled)
    chosen_clips = []
    while len(chosen_clips) < num_clips_needed:
        chosen_clips.extend(shuffled)
    chosen_clips = chosen_clips[:num_clips_needed]

    # SFX stopa synchronizovaná se střihy (bass impact na začátku + whooshe na střizích)
    cut_timestamps = [clip_len * i for i in range(1, num_clips_needed)]
    sfx_path = os.path.join(TEMP_DIR, f"sfx_{int(time.time())}.wav")
    build_sfx_track(cut_timestamps, target_dur, sfx_path)

    inputs = []
    for c in chosen_clips:
        inputs.extend(["-i", c])
    video_inputs = list(inputs)
    inputs.extend(["-i", audio_path])
    voice_idx = len(chosen_clips)

    inputs.extend(["-i", sfx_path])
    sfx_idx = voice_idx + 1

    music_idx = None
    if bg_music and os.path.exists(bg_music):
        inputs.extend(["-stream_loop", "-1", "-i", bg_music])
        music_idx = sfx_idx + 1

    filter_chains = []
    concat_video_inputs = []

    for i, c in enumerate(chosen_clips):
        # Rytmické střídání normálního záběru a punch-in zoomu (1.16x)
        if i % 2 == 0:
            scale_crop = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
        else:
            scale_crop = "scale=1252:2226:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"

        # Dynamické střídání počátečního offsetu pro klipy, které se v multicutu opakují (0.0s vs 1.5s)
        occ = chosen_clips[:i].count(c)
        start_trim = (occ * 1.5) % 2.5

        filter_chains.append(
            f"[{i}:v]trim=start={start_trim:.2f}:duration={clip_len},setpts=PTS-STARTPTS,fps=30,{_crop_prefix(c)}{scale_crop}[v{i}]"
        )
        concat_video_inputs.append(f"[v{i}]")

    concat_chain = f"{''.join(concat_video_inputs)}concat=n={len(chosen_clips)}:v=1:a=0[vbase]"
    filter_chains.append(concat_chain)

    ass_esc = ass_path.replace("\\", "/").replace(":", "\\:")
    sub_filter = f"subtitles=filename='{ass_esc}'" if os.name == 'nt' else f"subtitles='{ass_esc}'"
    filter_chains.append(f"[vbase]{sub_filter}[vout]")

    t0 = time.time()
    if not _two_pass_render(video_inputs, ";".join(filter_chains), audio_path, sfx_path,
                            bg_music if music_idx is not None else None, target_dur, output_path, "multicut"):
        return False
    print(f"-> Top-Tier multicut video ({len(chosen_clips)} střihů z kategorie {category.upper()}, punch-in, SFX) vyrenderováno za {time.time() - t0:.1f}s.")
    return True

def render_breakdown_video(target_clip_name: str, audio_path: str, ass_path: str, output_path: str, target_dur: float, category: str = None) -> bool:
    clip_path = os.path.join(BROLL_DIR, target_clip_name) if target_clip_name else None
    if not clip_path or not os.path.exists(clip_path) or os.path.getsize(clip_path) < 50000:
        all_brolls = sorted(glob.glob(os.path.join(BROLL_DIR, "*.mp4")))
        if not all_brolls:
            print(f"CHYBA: Cílový klip {target_clip_name} ani žádný jiný klip nebyl nalezen!")
            return False
        clip_path = all_brolls[0]
        target_clip_name = os.path.basename(clip_path)

    eff_category = category or classify_clip(target_clip_name)
    print(f"-> BREAKDOWN: Cílová scéna: '{target_clip_name}', Sémantická kategorie: '{eff_category.upper()}'.")

    bg_music = ensure_safe_bg_music()

    inputs = ["-i", clip_path]

    # Fáze 1 (0-3.5s): Normální rychlost hlavní scény
    # Fáze 2 (3.5-7.5s): Slow-motion (0.75x) + 1.35x digitální zoom na klíčový detail
    p1_dur = 3.5
    p2_native_start = 0.5
    p2_native_dur = 3.0
    p2_dur = 4.0

    filter_segments = [
        f"[0:v]trim=0:{p1_dur:.2f},setpts=PTS-STARTPTS,fps=30,{_crop_prefix(clip_path)}scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1[v0];",
        f"[0:v]trim={p2_native_start:.2f}:{p2_native_start + p2_native_dur:.2f},setpts=1.33333*(PTS-STARTPTS),fps=30,{_crop_prefix(clip_path)}scale=1458:2592,crop=1080:1920:(in_w-out_w)/2:(in_h-out_h)/2,setsar=1[v1];"
    ]
    concat_parts = ["[v0]", "[v1]"]
    cut_timestamps = [p1_dur, p1_dur + p2_dur]
    next_input_idx = 1

    # Fáze 3: Doplňkové záběry VÝHRADNĚ ze stejné sémantické kategorie!
    rem_dur = target_dur - (p1_dur + p2_dur)
    if rem_dur > 0.5:
        # Vybíráme pouze klipy stejné kategorie (např. policejní klipy pro policejní breakdown)
        cat_clips = get_category_clips(eff_category, exclude_clip=target_clip_name)
        # Přidáme i hlavní klip do fondu, abychom se k němu mohli znovu vrátit
        supp_pool = cat_clips + [clip_path]

        num_supp = max(1, math.ceil(rem_dur / 2.8))
        supp_dur = rem_dur / num_supp

        chosen_supp = []
        while len(chosen_supp) < num_supp:
            shuffled = list(supp_pool)
            random.shuffle(shuffled)
            chosen_supp.extend(shuffled)
        chosen_supp = chosen_supp[:num_supp]

        for i, supp_file in enumerate(chosen_supp):
            inputs.extend(["-i", supp_file])
            idx = next_input_idx
            next_input_idx += 1
            if i % 2 == 0:
                scale_crop = "scale=1252:2226:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"
            else:
                scale_crop = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"

            filter_segments.append(
                f"[{idx}:v]trim=0:{supp_dur:.2f},setpts=PTS-STARTPTS,fps=30,{_crop_prefix(supp_file)}{scale_crop}[v_supp_{i}];"
            )
            concat_parts.append(f"[v_supp_{i}]")
            cut_timestamps.append(p1_dur + p2_dur + (i + 1) * supp_dur)

    num_concat = len(concat_parts)
    concat_str = "".join(concat_parts)

    ass_esc = ass_path.replace("\\", "/").replace(":", "\\:")
    sub_filter = f"subtitles=filename='{ass_esc}'" if os.name == 'nt' else f"subtitles='{ass_esc}'"

    v_chain = "".join(filter_segments) + f"{concat_str}concat=n={num_concat}:v=1:a=0[vcat];[vcat]eq=contrast=1.06:saturation=1.08:brightness=0.01,{sub_filter}[vout]"

    video_inputs = list(inputs)
    inputs.extend(["-i", audio_path])
    voice_idx = next_input_idx
    next_input_idx += 1

    # SFX stopa
    sfx_path = os.path.join(TEMP_DIR, f"sfx_bd_{int(time.time())}.wav")
    build_sfx_track(cut_timestamps, target_dur, sfx_path)
    inputs.extend(["-i", sfx_path])
    sfx_idx = next_input_idx
    next_input_idx += 1

    t0 = time.time()
    if not _two_pass_render(video_inputs, v_chain, audio_path, sfx_path, bg_music, target_dur, output_path,
                            "breakdown"):
        return False
    print(f"-> Top-Tier Breakdown video ({eff_category.upper()}) se slow-mo zoomem, punch-in a SFX ({num_concat} segmentů) vyrenderováno za {time.time() - t0:.1f}s.")
    return True

def _build_header_title(category: str) -> str:
    if category == "moments":
        return "{\\c&H0000F5FF&}GTA 6{\\c&H00FFFFFF&} | NO FILTER"
    clean_cat = (category or "city").replace("_", " ").upper()
    return f"{{\\c&H0000F5FF&}}GTA 6{{\\c&H00FFFFFF&}} | {clean_cat}"


def _cleanup_temp_files(paths: list) -> None:
    """Best-effort removal of intermediate files inside TEMP_DIR."""
    temp_root = os.path.abspath(TEMP_DIR)
    for path in paths:
        if not path:
            continue
        try:
            abs_p = os.path.abspath(path)
            if abs_p.startswith(temp_root) and os.path.isfile(abs_p):
                os.remove(abs_p)
        except OSError:
            pass


def render_narrated_final_video(
    synced_video_path: str,
    audio_path: str,
    ass_path: str,
    output_path: str,
    total_dur: float,
    cut_timestamps: list,
    mode: str = "news",
) -> bool:
    """
    Burn Whisper ASS karaoke subtitles onto the frame-locked `synced_video_path`
    and mix voiceover (`audio_path`), transition SFX, and ducked background music.
    """
    if not os.path.exists(synced_video_path) or not os.path.exists(audio_path):
        print("CHYBA: Chybí synchronizované video nebo audio stopa z video_narrator!")
        return False

    ts = int(time.time())
    sfx_path = os.path.join(TEMP_DIR, f"sfx_vn_{ts}.wav")
    try:
        build_sfx_track(cut_timestamps or [], total_dur, sfx_path)
        bg_music = ensure_safe_bg_music()

        inputs = ["-i", synced_video_path, "-i", audio_path, "-i", sfx_path]
        ass_esc = ass_path.replace("\\", "/").replace(":", "\\:")
        sub_filter = f"subtitles=filename='{ass_esc}'" if os.name == "nt" else f"subtitles='{ass_esc}'"

        if mode == "breakdown":
            v_filter = f"[0:v]eq=contrast=1.06:saturation=1.08:brightness=0.01,{sub_filter}[vout]"
        else:
            v_filter = f"[0:v]{sub_filter}[vout]"

        # amix normalize=0: by default amix divides every input by the input count, which made the
        # voice ~3x quieter. Music is side-chain ducked under the voice, then the whole mix is
        # loudness-normalised to -14 LUFS (what Shorts/TikTok play back at).
        if bg_music and os.path.exists(bg_music):
            inputs.extend(["-stream_loop", "-1", "-i", bg_music])
            a_filter = (
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=1.0,asplit=2[voice][vkey];"
                "[3:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.20[bgraw];"
                "[bgraw][vkey]sidechaincompress=threshold=0.02:ratio=8:attack=15:release=350[bg];"
                "[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.6[sfx];"
                "[voice][bg][sfx]amix=inputs=3:duration=first:dropout_transition=0:normalize=0,"
                "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]"
            )
        else:
            a_filter = (
                "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=1.0[voice];"
                "[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.6[sfx];"
                "[voice][sfx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]"
            )

        filter_complex = f"{v_filter};{a_filter}"
        cmd = [
            FFMPEG_PATH, "-y", "-nostdin",
            *inputs,
            "-filter_complex", filter_complex,
            "-map", "[vout]",
            "-map", "[aout]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            "-t", f"{total_dur:.3f}",
            output_path,
        ]

        t0 = time.time()
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            print(f"FFmpeg final render selhal! Stderr:\n{res.stderr[-600:]}")
            return False
        print(f"-> Video-First finální render ({mode.upper()}, titulky, SFX, hudba) hotov za {time.time() - t0:.1f}s.")
        return True
    finally:
        _cleanup_temp_files([sfx_path])


def _run_legacy_fallback(mode: str, key: str, ts: int):
    """Fallback flow when Video-First Vision narration is unavailable."""
    # Never published -> never worth Gemini money: offline topic + Edge-TTS only (budget 300 CZK/month).
    client = None
    chosen_mode = random.choice(["news", "breakdown"]) if mode == "auto" else mode
    valid_scenes = []
    if chosen_mode == "breakdown":
        valid_scenes = [
            s for s in BREAKDOWN_SCENES
            if os.path.exists(os.path.join(BROLL_DIR, s.get("clip_name", "")))
            and os.path.getsize(os.path.join(BROLL_DIR, s.get("clip_name", ""))) > 50000
        ]
        if not valid_scenes:
            chosen_mode = "news"

    hist = load_history()
    past_titles = [h.get("title", "") for h in hist[-15:]]
    if chosen_mode == "breakdown":
        avail_scenes = [s for s in valid_scenes if s["title"] not in past_titles] or valid_scenes
        scene_item = random.choice(avail_scenes)
        data = generate_scene_breakdown_script(client, scene_item) if client else get_offline_breakdown_topic(past_titles)
    else:
        data = generate_100pct_unique_script(client) if client else get_offline_news_topic(past_titles)

    title = data.get("title", "Insane GTA 6 Secret You Missed")
    category = data.get("category", "city")
    script = data.get("script", "")
    description = data.get("description", "Insane GTA 6 details you missed! What do you think? 👇")
    clip_name = data.get("clip_name")

    aud = os.path.join(TEMP_DIR, f"voice_{ts}.mp3")
    ass = os.path.join(TEMP_DIR, f"subs_{ts}.ass")
    header_title = _build_header_title(category)
    dur = generate_voiceover(script, aud, ass, voice="Orion", api_key="", header_title=header_title)

    safe_title = "".join(c for c in title if c.isalnum() or c in (" ", "_", "-")).replace(" ", "_")
    out_path = os.path.join(OUTPUT_DIR, f"Short_{safe_title}_{ts}.mp4")

    if chosen_mode == "breakdown":
        success = render_breakdown_video(clip_name, aud, ass, out_path, dur, category=category)
        if not success:
            success = render_multicut_video(aud, ass, out_path, dur, category=category)
    else:
        success = render_multicut_video(aud, ass, out_path, dur, category=category)

    _cleanup_temp_files([aud, ass])
    used_clips = [clip_name] if clip_name else []
    return success, out_path, title, description, script, category, chosen_mode, used_clips


def _acquire_run_lock():
    """Prevent overlapping cron executions from corrupting history.json."""
    lock_path = os.path.join(TEMP_DIR, "auto_bot.lock")
    os.makedirs(TEMP_DIR, exist_ok=True)
    fh = open(lock_path, "w")
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:
        pass
    except OSError:
        fh.close()
        return None
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def _release_run_lock(fh) -> None:
    if not fh:
        return
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


OUTPUT_MAX_AGE_DAYS = 3


_QUIET = {"on": False}  # run_cycle: failed attempts of a live slot are logged, Discord only for the final outcome


def _report(dry_run: bool, ok: bool, slot, title, url: str = "", reasons: list = None, metrics: dict = None) -> None:
    """QA log for every cycle; Discord only for real (non dry-run) cycles. Never raises."""
    metrics = dict(metrics or {})
    try:
        import gemini_client
        cost = gemini_client.finish_run(title=title or "", ok=ok)
        if cost:
            metrics["cost_paid_czk"] = cost["paid_czk"]
            metrics["cost_equiv_czk"] = cost["equiv_czk"]
    except Exception:
        pass
    try:
        from qa_gate import log_result
        log_result({"slot": slot, "title": title, "ok": ok, "url": url, "dry_run": dry_run,
                    "reasons": reasons or [], **(metrics or {})})
    except Exception:
        pass
    if dry_run or _QUIET["on"]:
        return
    try:
        import notifier
        m = metrics or {}
        details = (f"slot {slot or '-'} | {m.get('variant', '?')} {m.get('duration', '?')} s | skore {m.get('score', '?')}"
                   if m.get("duration") else f"slot {slot or '-'}")
        if "cost_equiv_czk" in m:
            details += f" | Gemini {m['cost_paid_czk']:.2f} Kc (tokeny v hodnote {m['cost_equiv_czk']:.2f} Kc)"
        if ok:
            pass  # owner's wish (2026-12-03): no Discord message for a normal upload, only for problems
        else:
            notifier.notify_failure("; ".join(reasons or ["neznamy duvod"])[:900],
                                    (f"'{title}' | " if title else "") + details)
    except Exception as e:
        print(f"⚠️ Notifikace selhala: {type(e).__name__}")


def _purge_old_outputs(max_age_days: float = OUTPUT_MAX_AGE_DAYS) -> None:
    """Delete rendered videos in output/ older than `max_age_days` (by mtime). Runs inside the run lock,
    so a render in progress is never touched; symlinks and non-video files are left alone."""
    cutoff = time.time() - max_age_days * 86400
    removed, freed = 0, 0
    try:
        for entry in os.scandir(OUTPUT_DIR):
            if not entry.name.lower().endswith(".mp4") or not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            if st.st_mtime < cutoff:
                try:
                    os.remove(entry.path)
                    removed += 1
                    freed += st.st_size
                except OSError as e:
                    print(f"⚠️ Nelze smazat {entry.name}: {e}")
    except FileNotFoundError:
        return
    if removed:
        print(f"🧹 output/: smazano {removed} videi starsich nez {max_age_days:g} dny ({freed / 1e6:.0f} MB).")


def _publish_from_queue(history: list, schedule, privacy: str, reserve: bool = False):
    """Live slot: upload the oldest valid QA-passed video from queue/ (video_queue.py) instead of generating one.
    reserve=True: the reserve video (only when the slot produced nothing else).
    Returns "published" / "upload_failed", or False = nothing usable queued."""
    try:
        import video_queue
        item = video_queue.pop_ready(history, reserve=reserve)
    except Exception as e:
        print(f"⚠️ Fronta videi nedostupna: {type(e).__name__}: {str(e)[:160]}")
        return False
    if not item:
        return False
    q_path, meta = item
    label = "rezerva" if reserve else "fronta"
    print(f"📦 {label.capitalize()}: publikuji hotove video '{meta['title']}' (QA skore "
          f"{(meta.get('qa') or {}).get('score')}, {meta.get('duration')} s) misto generovani noveho.")
    return _publish_prepared(q_path, meta, history, schedule, privacy, source=label)


def _footage_caption(used_clips) -> str:
    """Short CC BY gameplay credit for the TikTok caption ('' without CC footage); never breaks a post."""
    try:
        from footage_credits import caption_credit
        return caption_credit(used_clips)
    except Exception:
        return ""


def _publish_prepared(q_path: str, meta: dict, history: list, schedule, privacy: str, source: str) -> str:
    """Upload a finished video with its metadata (queue sidecar format) and record it. -> "published" / "upload_failed"."""
    import video_queue
    q_title = meta["title"]
    qa = dict(meta.get("qa") or {})
    vid_url = upload_short(q_path, title=q_title, description=meta.get("description", ""), privacy=privacy,
                           schedule=schedule, delete_after=False, category=meta.get("category", "city"),
                           music=meta.get("music"), used_clips=meta.get("used_clips"))
    if not vid_url:
        _report(dry_run=False, ok=False, slot=schedule, title=q_title,
                reasons=[f"YouTube upload ({source}) nevratil URL"], metrics=qa)
        return "upload_failed"
    save_to_history(
        q_title, meta.get("script", ""), category=meta.get("category"), used_clips=meta.get("used_clips"),
        mode=meta.get("mode"), video_id=str(vid_url).rstrip("/").rsplit("/", 1)[-1],
        topic=meta.get("topic"), angle=meta.get("angle"), topic_source=meta.get("topic_source"),
        hook_text=meta.get("hook_text"), hook_line=meta.get("hook_line"), duration=meta.get("duration"),
        length_variant=meta.get("length_variant"), cta_line=meta.get("cta_line"), from_queue=True,
        music=meta.get("music") or "Newer Wave",
    )
    _report(dry_run=False, ok=True, slot=schedule, title=q_title, url=vid_url, metrics=dict(qa, source=source))
    if os.getenv("BUFFER_API_KEY"):
        try:
            from tiktok_buffer import post_video_to_buffer_queue
            post_video_to_buffer_queue(q_path, caption=f"{q_title} #GTA6 #Gaming #Shorts #Viral" + _footage_caption(meta.get("used_clips")),
                                       channel_filter="GTA")
        except Exception as e:
            print(f"⚠️ Varování: Upload na TikTok přes Buffer selhal: {e}")
    video_queue.remove(q_path)
    return "published"


def run_cycle(
    schedule: str = None,
    privacy: str = "unlisted",
    dry_run: bool = False,
    mode: str = "auto",
    no_upload: bool = False,
    length: str = "auto",
):
    lock_fh = _acquire_run_lock()
    if lock_fh is None:
        print("⚠️ Jiná instance auto_bot.py právě běží (lockfile aktivní). Ukončuji tento souběžný běh.")
        return

    live = not (dry_run or no_upload)
    if not live:
        try:
            _run_cycle_locked(schedule=schedule, privacy=privacy, dry_run=dry_run, mode=mode, no_upload=no_upload,
                              length=length)
        except Exception as e:
            _report(dry_run=True, ok=False, slot=schedule, title=None,
                    reasons=[f"pad cyklu: {type(e).__name__}: {str(e)[:300]}"])
            raise
        finally:
            _release_run_lock(lock_fh)
        return

    # Live slot: two Shorts every day, an empty slot is the worst outcome (owner, 2026-12-04).
    # 1st attempt -> on failure a 2nd attempt (not after a Gemini 402 / upload error) -> the reserve video ->
    # the best attempt that only missed the script score. Discord only if the slot really stays empty.
    try:
        _QUIET["on"] = True
        results = [_attempt_cycle(schedule, privacy, mode, length)]
        first = results[0]
        # Score 6 without a technical fault: publish it instead of paying ~3 Kc for attempt 2 (Dec 2026 budget;
        # score-6 videos got the same ~1.2k views as score 7-8).
        near_miss = (first["status"] == "failed" and first.get("candidate")
                     and not first["meta"]["qa"].get("hard_fail") and (first["meta"]["qa"].get("score") or 0) >= 6)
        if near_miss:
            print(f"ℹ️ Skore {first['meta']['qa'].get('score')}/10 bez technicke chyby - publikuji ho, druhy pokus "
                  "by stal dalsi kredit.")
            status = _publish_prepared(first["candidate"], first["meta"], load_history(), schedule, privacy,
                                       source="nahradni pokus")
            results[0] = dict(first, status=status)
        if results[0]["status"] in ("failed", "crash"):
            print("\n🔁 Prvni pokus neprosel - zkousim vyrobit video znovu (slot nesmi zustat prazdny).")
            results.append(_attempt_cycle(schedule, privacy, mode, "auto" if length == "moments" else length))
        status = results[-1]["status"]
        if status not in ("published", "upload_failed"):
            history = load_history()
            status = _publish_from_queue(history, schedule, privacy, reserve=True) or status
            if status not in ("published", "upload_failed") and results[-1]["status"] == "billing":
                # Only the paced DAILY limit stopped it and no reserve is left: one more attempt may use the
                # rest of the month's budget (owner: no empty slots; the 300 Kc month cap still holds).
                import gemini_client
                st = gemini_client.budget_state()
                if st["spent_czk"] < st["budget_czk"] - 3.0:
                    print(f"💰 Bez rezervy: posledni pokus smi prekrocit denni limit (mesic {st['spent_czk']:.0f}"
                          f"/{st['budget_czk']:.0f} Kc).")
                    gemini_client.SLOT_OVERRIDE["on"] = True
                    try:
                        results.append(_attempt_cycle(schedule, privacy, mode, "short"))
                    finally:
                        gemini_client.SLOT_OVERRIDE["on"] = False
                    status = results[-1]["status"]
            if status not in ("published", "upload_failed"):
                cands = [r for r in results if r.get("candidate") and not r["meta"]["qa"].get("hard_fail")]
                if cands:
                    best = max(cands, key=lambda r: r["meta"]["qa"].get("score") or 0)
                    print(f"⚠️ Posledni moznost: publikuji nejlepsi pokus '{best['meta']['title']}' "
                          f"(QA skore {best['meta']['qa'].get('score')}), aby slot nezustal prazdny.")
                    status = _publish_prepared(best["candidate"], best["meta"], history, schedule, privacy,
                                               source="nahradni pokus")
        _QUIET["on"] = False
        if status == "published":
            _ensure_reserve(mode)
        else:
            reasons = []
            for r in results:
                reasons.extend(r.get("reasons") or [])
            if status != "upload_failed":  # an upload error was already reported by _publish_prepared
                _notify_empty_slot(schedule, reasons)
    finally:
        _QUIET["on"] = False
        _release_run_lock(lock_fh)


def _attempt_cycle(schedule, privacy: str, mode: str, length: str) -> dict:
    """One generate -> QA -> upload attempt of a live slot; never raises (a crash becomes status "crash")."""
    try:
        return _run_cycle_locked(schedule=schedule, privacy=privacy, mode=mode, length=length) or {"status": "failed"}
    except Exception as e:
        import traceback
        traceback.print_exc()
        reason = f"pad cyklu: {type(e).__name__}: {str(e)[:300]}"
        _report(dry_run=False, ok=False, slot=schedule, title=None, reasons=[reason])
        return {"status": "crash", "reasons": [reason]}


def _notify_empty_slot(schedule, reasons: list) -> None:
    try:
        import notifier
        uniq = list(dict.fromkeys(str(r) for r in reasons)) or ["neznamy duvod"]
        notifier.notify_failure(("SLOT ZUSTAL PRAZDNY (2 pokusy, zadna rezerva): " + "; ".join(uniq))[:900],
                                f"slot {schedule or '-'}")
    except Exception as e:
        print(f"⚠️ Notifikace selhala: {type(e).__name__}")


def _ensure_reserve(mode: str = "auto") -> None:
    """After a live upload: make one reserve video (classic SHORT, ~1-4 Kc) when none is waiting, so a failed
    slot later still gets a Short. Skipped when the paced budget is above 90 %."""
    try:
        import video_queue
        if video_queue.has_reserve():
            return
        import gemini_client
        if gemini_client.budget_state()["ratio"] > 0.9:
            print("📦 Rezerva: rozpocet nad 90 % - rezervni video ted nedelam.")
            return
    except Exception as e:
        print(f"⚠️ Rezerva: kontrola selhala ({e})")
        return
    print("\n📦 Rezerva: vyrabim jedno zalozni video pro pripad, ze by nejaky slot selhal.")
    try:
        _run_cycle_locked(schedule=None, mode=mode, length="short", reserve=True)
    except (Exception, SystemExit) as e:
        print(f"⚠️ Rezerva se nevyrobila: {type(e).__name__}: {str(e)[:200]}")


def _run_cycle_locked(
    schedule: str = None,
    privacy: str = "unlisted",
    dry_run: bool = False,
    mode: str = "auto",
    no_upload: bool = False,
    length: str = "auto",
    reserve: bool = False,
):
    """One cycle. Returns {"status": published|failed|billing|upload_failed|dry, ...}; a QA failure of a live
    slot also returns the rendered video ("candidate") with its metadata for run_cycle's last resort."""
    print("\n" + "=" * 60)
    print("  ZAHÁJENÍ AUTOMATICKÉHO CYKLU GTA 6 SHORTS (VIDEO-FIRST)")
    print("=" * 60)
    # Local server time (the LXC runs in Europe/Prague) -> lets us check in cron.log that cron fires on time.
    print(f"Start: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')} | slot: {schedule or '-'}")
    _purge_old_outputs()
    try:
        import gemini_client
        gemini_client.start_run(label=f"slot {schedule or '-'}" + (" rezerva" if reserve else " dry-run" if (dry_run or no_upload) else ""))
    except Exception as e:
        print(f"⚠️ Sledovani utraty nedostupne: {e}")

    key = os.environ.get("GEMINI_API_KEY")
    ts = int(time.time())
    skip_upload = bool(dry_run or no_upload or reserve)
    history = load_history()

    # Live slot: a finished, QA-passed video waiting in queue/ goes out first (no Gemini cost).
    if not skip_upload:
        q_status = _publish_from_queue(history, schedule, privacy)
        if q_status:
            print("\n" + "=" * 60)
            print("  CYKLUS DOKONCEN (video z fronty).")
            print("=" * 60 + "\n")
            return {"status": q_status}

    print(f"Režim generování: {mode.upper()}")

    success = False
    out_path = ""
    title = "GTA 6's New System Changes Everything"
    description = "Are you ready for this massive gameplay overhaul? What feature are you most hyped for? 👇"
    script = ""
    category = "city"
    chosen_mode = mode
    used_clips = []
    total_dur = 0.0
    hook_text = ""
    hook_line = ""

    # 0. Learn from the channel's results + choose WHAT this Short is about (trend or evergreen topic)
    learning = None
    topic = None
    try:
        from analytics_engine import load_learning
        learning = load_learning(history)
        if learning:
            print(f"📈 Učení z {learning['n_videos']} videí | váhy kategorií: {learning['category_weights']}")
    except Exception as e:
        print(f"⚠️ Analytics přeskočeno: {e}")
    try:
        from google import genai as _genai
        from trend_engine import choose_topic, ensure_topic_facts, load_trends
        from video_narrator import _load_api_key, discover_broll_clips
        from gemini_client import make_client
        _tclient = make_client(_load_api_key(api_key=key, broll_dir=BROLL_DIR))
        clip_counts, fresh_counts = {}, {}
        from video_narrator import _extract_recent_history, RECENT_CLIP_VIDEOS
        _rec = _extract_recent_history(history)[0]
        _cut = max(_rec.values(), default=0) - RECENT_CLIP_VIDEOS
        for _c in discover_broll_clips(BROLL_DIR):
            clip_counts[_c["category"]] = clip_counts.get(_c["category"], 0) + 1
            if _rec.get(_c["clip_name"], 0) <= _cut:
                fresh_counts[_c["category"]] = fresh_counts.get(_c["category"], 0) + 1
        topic = choose_topic(history, clip_counts, trends=load_trends(_tclient), learning=learning,
                             fresh_counts=fresh_counts)
        if topic:
            print(f"🎯 Téma: [{topic['source']} | {topic['category']} | {topic['angle']}] {topic['topic']}")
            # top3 / stop_doing / gta5_vs_6 only with >= 3 verified facts (1 grounded search), else watch_closely
            topic = ensure_topic_facts(_tclient, topic)
    except Exception as e:
        print(f"⚠️ Výběr tématu selhal ({e}), téma se určí z klipů jako dřív.")

    # Short (~30 s) / long (~50 s): alternate, lean towards the winner once analytics shows a clear one.
    length_variant = "short"
    try:
        from analytics_engine import choose_length_variant
        length_variant = length if length in ("short", "long") else choose_length_variant(history, learning)
    except Exception as e:
        print(f"⚠️ Volba délky selhala ({e}), použiji SHORT.")
    print(f"⏱️ Délková varianta: {length_variant.upper()} (váhy: {(learning or {}).get('length_weights', {})})")
    # MOMENTS format (game dialogue as the payoff, moments_video.py): every other video while it is tested.
    use_moments = False
    if mode == "auto" and length in ("auto", "moments") and not reserve:
        try:
            import moments_video
            use_moments = (moments_video.available(history) if length == "moments"
                           else moments_video.want_moments(history, learning))
        except Exception as e:
            print(f"⚠️ Format MOMENTY nedostupny: {e}")
    if use_moments:
        print("🎬 Format: MOMENTY (hlasky ze hry jako pointa)")
    cta_line = ""

    temp_artifacts = []
    narrated = None
    try:
        print("[1/4] Sestavuji tichý B-roll sestřih a spouštím Gemini Vision (Watch-Then-Narrate)...")
        narrate_kwargs = dict(
            broll_dir=BROLL_DIR,
            temp_dir=TEMP_DIR,
            mode=mode,
            history=history,
            voice="Orion",
            api_key=key,
            topic=topic,
            learning_text=(learning or {}).get("text"),
            length_variant=length_variant,
        )
        if use_moments:
            try:
                import moments_video
                narrated = moments_video.create_moments_video(BROLL_DIR, TEMP_DIR, history, voice="Orion", api_key=key)
                topic = {"topic": narrated["title"], "angle": "moments", "source": "moments", "category": "moments"}
            except BillingExhaustedError:
                raise
            except Exception as m_err:
                print(f"⚠️ Format MOMENTY selhal ({str(m_err)[:200]}) - delam klasicke video.")
                narrated = None
        if narrated is None:
            try:
                narrated = create_narrated_video_sequence(**narrate_kwargs)
            except LowClipVarietyError as var_err:
                # One clip repeated over most beats flops (one-clip Shorts flopped). One retry as a NEWS multicut.
                print(f"⚠️ Malo ruznych klipu ({var_err}) - zkousim znovu v rezimu NEWS.")
                narrate_kwargs["mode"] = "news"
                narrated = create_narrated_video_sequence(**narrate_kwargs)
        length_variant = narrated.get("length_variant", length_variant)
        cta_line = narrated.get("cta_line", "")
        hook_text = narrated.get("hook_text", "")
        hook_line = narrated.get("hook_line", "")

        title = narrated.get("title", title)
        category = narrated.get("category", category)
        script = narrated.get("script", "")
        description = narrated.get("description", description)
        chosen_mode = narrated.get("mode", mode)
        used_clips = narrated.get("used_clips", [])
        synced_video_path = narrated["synced_video_path"]
        audio_path = narrated["audio_path"]
        montage_raw_path = narrated.get("montage_raw_path")
        cut_timestamps = narrated.get("cut_timestamps", [])
        total_dur = float(narrated.get("total_duration", 0.0))
        segments = narrated.get("segments", [])
        model_used = narrated.get("model_used", "unknown")

        temp_artifacts.extend([montage_raw_path, synced_video_path, audio_path])
        temp_artifacts.extend(seg.get("audio_path") for seg in segments if isinstance(seg, dict))

        print(f"\n[2/4] Vision model: {model_used} | Téma: '{title}' (Kategorie: {category}, Režim: {chosen_mode})")
        print(f"      Segmentů: {len(segments)} | Celková délka: {total_dur:.2f}s")
        for seg in segments:
            print(
                f"      - [{seg['index']}] {seg['clip_name']} ({seg['duration']:.2f}s): "
                f"{seg['visual_summary']} -> \"{seg['narration']}\""
            )
        print(f"Popisek: \"{description}\"\n")

        ass_path = os.path.join(TEMP_DIR, f"subs_vn_{ts}.ass")
        temp_artifacts.append(ass_path)
        print("[3/4] Generuji Whisper ASS karaoke titulky a finální video s hudbou a SFX...")
        header_title = _build_header_title(category)
        whisper_dur = transcribe_and_make_subtitles(
            audio_path, ass_path, header_title=header_title, hook_text=narrated.get("hook_text", ""),
            # subtitle text = the script (Whisper only times the words: no "Vise City")
            script_segments=narrated.get("subtitle_segments") or segments,
        )
        if total_dur <= 0.0:
            total_dur = whisper_dur

        safe_title = "".join(c for c in title if c.isalnum() or c in (" ", "_", "-")).replace(" ", "_")
        out_path = os.path.join(OUTPUT_DIR, f"Short_{safe_title}_{ts}.mp4")
        success = render_narrated_final_video(
            synced_video_path=synced_video_path,
            audio_path=audio_path,
            ass_path=ass_path,
            output_path=out_path,
            total_dur=total_dur,
            cut_timestamps=cut_timestamps,
            mode=chosen_mode,
        )
    except BillingExhaustedError as bill_err:
        # 402 = prepaid Gemini credits are gone. No retries, no fallback video: this slot is skipped.
        # Our own budget guard (daily limit hit, paid key off, free key out) is not a real 402: no top-up needed.
        if "rozpocet vycerpan" in str(bill_err).lower():
            why = "denni limit rozpoctu Gemini vycerpan (placeny klic do pulnoci vypnut, free klic bez kvoty)"
        else:
            why = "Gemini kredit vycerpan (402) - dobij kredit v AI Studiu"
        print(f"⛔ {why} - nove video ted nevyrobim. ({str(bill_err)[:160]})")
        _report(dry_run=skip_upload, ok=False, slot=schedule, title=None, reasons=[why])
        return {"status": "billing", "reasons": [why]}
    except VideoNarratorError as vn_err:
        # The legacy pipeline (old prompts, generic clips) is never good enough to go public:
        # it only renders into output/ for a manual look, upload is forced off.
        print(f"⚠️ Video-First pipeline selhal ({vn_err}). Legacy fallback jen vyrenderuje video do output/ - NEPUBLIKUJE se.")
        skip_upload = True
        narrated = None
        success, out_path, title, description, script, category, chosen_mode, used_clips = _run_legacy_fallback(
            mode=mode, key=key, ts=ts
        )
    finally:
        _cleanup_temp_files(temp_artifacts)

    if not success:
        print("Chyba při renderování videa!")
        _report(dry_run=skip_upload, ok=False, slot=schedule, title=title, reasons=["render videa selhal (ffmpeg)"])
        if skip_upload:
            sys.exit(1)
        return {"status": "failed", "reasons": ["render videa selhal (ffmpeg)"]}

    print(f"\nUSPECH! Video vyrenderováno: {os.path.basename(out_path)}")

    def _video_meta(qa: dict) -> dict:
        return {"title": title, "description": description, "category": category, "mode": chosen_mode,
                "script": script, "used_clips": used_clips, "topic": (topic or {}).get("topic"),
                "angle": (topic or {}).get("angle"), "topic_source": (topic or {}).get("source"),
                "hook_text": hook_text, "hook_line": hook_line,
                "duration": round(float((narrated or {}).get("total_duration") or total_dur or 0.0), 1),
                "length_variant": (narrated or {}).get("length_variant", length_variant), "cta_line": cta_line,
                "music": LAST_MUSIC_NAME, "qa": qa}

    # 3b. Quality gate: a failed live slot is retried by run_cycle (then reserve / best attempt).
    qa_metrics: dict = {}
    fail_result = None
    if narrated is None:
        _report(dry_run=skip_upload, ok=False, slot=schedule, title=title,
                reasons=["Video-First pipeline selhal, legacy video jen v output/ (nepublikuje se)"])
        fail_result = {"status": "failed", "reasons": ["Video-First pipeline selhal"]}
    else:
        from qa_gate import check as _qa_check
        qa_ok, qa_reasons, qa_metrics = _qa_check(narrated, out_path, BROLL_DIR)
        print(f"[QA] {'PROSLO' if qa_ok else 'NEPROSLO'} | skore {qa_metrics.get('score')} | "
              f"{qa_metrics.get('duration')} s ({qa_metrics.get('variant')}) | CTA {qa_metrics.get('cta')}")
        for r_ in qa_reasons:
            print(f"   [QA] {r_}")
        length_variant = narrated.get("length_variant", length_variant)  # QA relabels a length miss
        if not qa_ok:
            if not skip_upload:
                print(f"⛔ Quality gate neprosel - video zustava v output/.")
                fail_result = {"status": "failed", "reasons": qa_reasons, "candidate": out_path,
                               "meta": _video_meta(dict(qa_metrics, reasons=qa_reasons[:3]))}
            _report(dry_run=skip_upload, ok=False, slot=schedule, title=title, reasons=qa_reasons, metrics=qa_metrics)
            skip_upload = True
            narrated = None  # already reported

    result = fail_result or {"status": "dry"}
    # 4. Upload & Uložení do historie
    if not skip_upload:
        print("\n[4/5] Nahrávám na YouTube (100% bezpečné pro monetizaci)...")
        vid_url = upload_short(out_path, title=title, description=description, privacy=privacy, schedule=schedule, delete_after=False, category=category, music=LAST_MUSIC_NAME,
                               used_clips=used_clips)
        if vid_url:
            save_to_history(
                title, script, category=category, used_clips=used_clips, mode=chosen_mode,
                video_id=str(vid_url).rstrip("/").rsplit("/", 1)[-1],
                topic=(topic or {}).get("topic"), angle=(topic or {}).get("angle"),
                topic_source=(topic or {}).get("source"), hook_text=hook_text, hook_line=hook_line,
                duration=round(float(total_dur or 0.0), 1), length_variant=length_variant, cta_line=cta_line,
                music=LAST_MUSIC_NAME,
            )
            print(f"-> Téma '{title}' úspěšně uloženo do historie kanálu.")
            _report(dry_run=False, ok=True, slot=schedule, title=title, url=vid_url, metrics=qa_metrics)
            result = {"status": "published"}
        else:
            result = {"status": "upload_failed", "reasons": ["YouTube upload nevratil URL"]}
            _report(dry_run=False, ok=False, slot=schedule, title=title, reasons=["YouTube upload nevratil URL"],
                    metrics=qa_metrics)

        # 5. Cross-post na TikTok přes Buffer (pokud je nastaven klíč)
        if os.getenv("BUFFER_API_KEY"):
            try:
                from tiktok_buffer import post_video_to_buffer_queue
                print("\n[5/5] Přidávám video do Buffer fronty pro TikTok...")
                caption = f"{title} #GTA6 #Gaming #Shorts #Viral"
                post_video_to_buffer_queue(out_path, caption=caption + _footage_caption(used_clips), channel_filter="GTA")
            except Exception as e:
                print(f"⚠️ Varování: Upload na TikTok přes Buffer selhal: {e}")

        # Úklid lokálního vyrenderovaného videa pouze pokud upload na YouTube uspěl
        if vid_url:
            try:
                if os.path.exists(out_path):
                    os.remove(out_path)
                    print(f"Čistím disk: smazáno vyrenderované video {os.path.basename(out_path)}.")
            except Exception:
                pass
        else:
            print(f"⚠️ Video {os.path.basename(out_path)} ponecháno na disku, protože YouTube upload nevrátil URL.")
    elif dry_run or no_upload or reserve:
        print("[DRY RUN / NO UPLOAD] Nahrávání přeskočeno, video zachováno.")
        if narrated is not None:  # dry run that passed QA: log it (no Discord message)
            _report(dry_run=True, ok=True, slot=schedule, title=title, metrics=qa_metrics)
            try:  # metadata for the queue; publishing it needs an explicit `video_queue.py add`
                import video_queue
                video_queue.write_sidecar(out_path, _video_meta(qa_metrics))
                if reserve:
                    print(f"📦 Rezerva ulozena: {video_queue.add(out_path, reserve=True)}")
                else:
                    print(f"📦 Proslo QA - do fronty: venv/bin/python3 video_queue.py add output/{os.path.basename(out_path)}")
            except (Exception, SystemExit) as e:
                print(f"⚠️ Metadata pro frontu / rezerva se neulozila: {e}")

    print("\n" + "=" * 60)
    print("  CYKLUS DOKONCEN! VIDEO VYTVORENO BEZ COPYRIGHT CLAIMS.")
    print("=" * 60 + "\n")
    return result

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--schedule", default=None, help="Čas publikace v Europe/Prague (např. 19:00 nebo 00:30)")
    p.add_argument("--privacy", default="unlisted", choices=["public", "unlisted", "private"])
    p.add_argument("--dry-run", action="store_true", help="Vyrenderovat video lokálně bez uploadu")
    p.add_argument("--no-upload", action="store_true", help="Alias pro --dry-run: přeskočit upload na YouTube/TikTok")
    p.add_argument("--mode", default="auto", choices=["auto", "news", "breakdown"], help="Režim videa: news (multicut faktů), breakdown (rozbor konkrétní scény se slow-mo zoomem), nebo auto")
    p.add_argument("--length", default="auto", choices=["auto", "short", "long", "moments"],
                   help="Délka: short (~30 s), long (~50 s), auto = střídání podle historie a analytiky")
    args = p.parse_args()
    run_cycle(schedule=args.schedule, privacy=args.privacy, dry_run=args.dry_run, mode=args.mode,
              no_upload=args.no_upload, length=args.length)
