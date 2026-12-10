"""Discord-Bot: setzt das Server-Icon je nach Tageszeit und Jahreszeit.

Start:
    python bot.py            # Dauerbetrieb (prueft regelmaessig)
    python bot.py --once     # einmalig setzen und beenden (z. B. fuer cron)
    python bot.py --check    # nur pruefen (Login, Rechte, Bilder), nichts aendern
"""

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import os
import random
import re
import signal
import sys
import time
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

# Die .env MUSS vor den Feature-Modulen geladen werden. Stand sie wie frueher
# erst hinter allen Importen, lasen alle Module, die eine Einstellung schon beim
# Import holen, die .env nie: unter systemd (ohne EnvironmentFile) blieb u. a.
# GUILD_ID fuer die Server-Einstellungen 0 - Server-Icon und $FLO-Aktie waren
# auf dem Hauptserver deshalb von Haus aus AUS, obwohl die Einstellungen selbst
# "auf dem Hauptserver an" versprechen. In Docker (Werte als echte Umgebung)
# waeren dieselben Werte dagegen wirksam gewesen - zwei Betriebsarten, zwei
# verschiedene Flos. Jetzt verhalten sich beide gleich.
#
# FLO_TESTLAUF=1 (setzt testhilfe/lauf.py): Tests auf dem Server duerfen nicht
# die echte .env ziehen.
if os.getenv("FLO_TESTLAUF", "") != "1":
    load_dotenv()

import admin
import ai
import arbeit
import basis
import bayern
import casino
import clips
import cmdnorm
import economy
import features
import floaktie
import fun
import food
import games
import geburtstage
import guildcfg
import handel
import giveaway
import laufzeit
import laune
import lotto
import schulden
import luxus
import media
import merchant
import moderation
import music
import musikstats
import musikzustand
import nachhaken
import numfmt
import playlists
import profil
import titles
import umfrage
import render
import schedule_logic
import steal
import store
import terraria
import uhr
import voicegags
import webpanel
import gehirn
import words
import zitate

# WICHTIG: Der Bot laeuft als 'python bot.py' - dieses Modul heisst dann
# '__main__'. Die Feature-Module (admin, casino, games, economy) machen aber
# lazy 'import bot' fuer client/protect_message. Ohne den Alias unten wuerde
# das bot.py ein ZWEITES Mal ausfuehren: doppelte Setups im Log, ein zweiter
# (nie eingeloggter) discord.Client, dessen get_channel() immer None liefert,
# und ein Loesch-Schutz, der ins Leere zeigt. Der Alias sorgt dafuer, dass
# 'import bot' IMMER dieses laufende Modul liefert.
if __name__ == "__main__":
    sys.modules.setdefault("bot", sys.modules[__name__])

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
# httpx schreibt JEDE Anfrage ab INFO ins Log ("HTTP Request: POST
# https://api.groq.com/... 200 OK") - eine Zeile pro KI-Antwort, dazu jeder
# Hintergrundjob. Die echten Fehler gingen darin unter; was wirklich schiefgeht,
# meldet ai.py ohnehin selbst als "KI-Fehler: ...". Warnungen kommen weiter durch.
# Neuere openai-Pakete bringen httpx als 'httpx2'/'httpcore2' mit - mit anderem
# Logger-Namen, aber derselben Zeile. Dasselbe beim Web-Panel: aiohttp schreibt
# jeden Abruf ('"GET /api/overview HTTP/1.1" 200'), und die offene Uebersicht
# fragt alle 6 s nach, die BotSicht alle 2,5 s - bis zu 1400 Zeilen pro Stunde.
for _laut in ("httpx", "httpcore", "httpx2", "httpcore2", "openai", "aiohttp.access"):
    logging.getLogger(_laut).setLevel(logging.WARNING)
log = logging.getLogger("dcbot")
# Die relativen tasks.loop (alle 'seconds=...') planen ab jetzt statt ab der
# letzten Soll-Zeit - sonst schlafen sie nach dem Uhrsprung zurueck kurz nach
# dem Booten zwei Stunden lang (siehe uhr.py). Vor dem Bau des Clients, also
# bevor der erste Loop startet.
uhr.zeitsprungfest_machen()

# Laeuft Flo in Docker? (docker/Dockerfile setzt FLO_LAUFZEIT=docker)
IN_DOCKER = (os.getenv("FLO_LAUFZEIT", "").strip().lower() == "docker"
             or Path("/.dockerenv").exists())
# Dauerbetrieb = der echte Bot (nicht --once/--check, nicht importiert von
# Tests oder Werkzeugen). Nur dann gelten die Startwachen unten.
_DAUERBETRIEB = __name__ == "__main__" and not ({"--once", "--check"} & set(sys.argv[1:]))


def _startwachen():
    """Drei Pruefungen, BEVOR irgendein Modul seine Daten laedt.

    1. discord.py muss neu genug sein. Seit dem 01.03.2026 laesst Discord nur
       noch Ende-zu-Ende-verschluesselte Voice-Verbindungen zu (DAVE) - das
       kann discord.py erst ab 2.7 (mit dem Paket 'davey'). Die neuen Panels
       brauchen 2.7.1. Ein altes venv soll klar sagen, was fehlt, statt mit
       einem ImportError irgendwo in der Mitte umzufallen.
    2. Der Datenordner muss der richtige sein. Seit die .env VOR den Modulen
       geladen wird, wirkt ein DATA_DIR aus der .env zum ersten Mal wirklich.
       Zeigt es auf einen leeren Ordner, waehrend neben bot.py die echten Daten
       liegen, wuerde Flo mit leeren Konten starten - also lieber gar nicht.
    3. Nur EIN Flo gleichzeitig (systemd UND Docker waeren zwei) - siehe
       store.einzelbetrieb_sichern.
    Ein Fehler beendet den Prozess nach einer Minute Wartezeit - so kreist ein
    Neustart-Automat (systemd, Docker) nicht im Sekundentakt."""
    import store
    if discord.version_info < (2, 7, 1):
        _abbruch(f"discord.py {discord.__version__} ist zu alt (gebraucht: 2.7.1 fuer "
                 "Voice/DAVE und die neuen Panels). Auf dem Server einmal:  "
                 "venv/bin/pip install -r requirements.txt")
    eigen = Path(__file__).resolve().parent / "data"
    ziel = Path(store.DATA_DIR)
    try:
        anders = ziel.resolve() != eigen.resolve()
    except OSError:
        anders = False
    if anders and any(eigen.glob("*.json")) and not (ziel.is_dir() and any(ziel.glob("*.json"))):
        _abbruch(f"DATA_DIR zeigt auf {ziel} - dort liegen keine Daten, in {eigen} "
                 f"aber schon. Mit dem falschen Ordner startet Flo mit leeren Konten. "
                 f"DATA_DIR aus der .env nehmen oder die Daten dorthin kopieren.")
    frei, wer = store.einzelbetrieb_sichern()
    if not frei:
        _abbruch(f"Flo laeuft schon ({wer}) - zweimal gleichzeitig gaebe doppelte "
                 f"Antworten und verlorene Daten. Erst den anderen stoppen "
                 f"(systemctl stop flobot bzw. docker compose -f docker/compose.yaml down).",
                 code=0)
    log.info("Datenordner: %s (Sperre gehalten)%s", ziel, " [Docker]" if IN_DOCKER else "")


def _abbruch(text, code=1):
    log.error("Start abgebrochen: %s", text)
    time.sleep(float(os.getenv("FLO_ABBRUCH_WARTEN", "60") or "60"))
    sys.exit(code)


if _DAUERBETRIEB:
    _startwachen()

TOKEN = os.getenv("DISCORD_TOKEN")
APPLICATION_ID = os.getenv("APPLICATION_ID", "")
# HAUPTSERVER - Flos Zuhause. Flo laeuft auf ALLEN Servern, auf die er eingeladen
# wird; diese ID ist keine Sperre mehr, sondern sagt nur, wo die Sachen von Haus
# aus AN sind, die man einem fremden Server nicht ungefragt antut (Server-Icon
# tauschen, den Aktienkurs bewegen). Alles Weitere stellt jeder Server selbst ein
# (guildcfg). Ohne GUILD_ID laeuft der Bot trotzdem - dann eben ohne Zuhause.
GUILD_ID = int(os.getenv("GUILD_ID", "0"))

# Bann-Wache: diese Leute sind auf dem Hauptserver dauerhaft gebannt. Flo sieht
# jede Minute nach - ist der Bann weg (entbannt), bannt er sie wieder.
BANN_WACHE_SERVER = 1453867645660303527
BANN_WACHE_LEUTE = (873251571906002985, 1296174118617612380)
BANN_WACHE_SEKUNDEN = 60
# Bot-Besitzer: nur diese Person darf den ganzen Bot per 'Flo restart' neu starten.
# Standard = Secoolio; per .env (OWNER_ID) ueberschreibbar.
OWNER_ID = int(os.getenv("OWNER_ID", "1040135855710404659") or "0")
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Berlin"))
IMAGE_DIR = Path(os.getenv("IMAGE_DIR", str(Path(__file__).resolve().parent)))
CHECK_INTERVAL_SECONDS = float(os.getenv("CHECK_INTERVAL_SECONDS", "60"))
STATUS_INTERVAL_SECONDS = float(os.getenv("STATUS_INTERVAL_SECONDS", "10"))

# Auto-Loeschen: In diesen Channels werden ALLE Nachrichten (auch die des Bots
# selbst) nach AUTODELETE_SECONDS Sekunden geloescht. Mehrere IDs per Komma
# trennen. Der Bot braucht dort das Recht 'Nachrichten verwalten' (Manage
# Messages). Leerer Wert -> Funktion aus.
AUTODELETE_SECONDS = float(os.getenv("AUTODELETE_SECONDS", "60"))
AUTODELETE_CHANNEL_IDS = {
    int(part)
    for part in re.split(
        r"[,\s]+", os.getenv("AUTODELETE_CHANNEL_IDS", "1512045750362837013").strip()
    )
    if numfmt.ist_zahl(part)
}
# Sicherheitsnetz: Wie oft (Sekunden) ein Hintergrund-Sweep die Auto-Loesch-
# Channels nach Altlasten durchforstet - Backlog, der vor dem Start lag, oder
# Nachrichten, die einen Neustart im 60-s-Fenster ueberlebt haben. Geloescht wird
# ALLES, was aelter als AUTODELETE_SECONDS ist (ausser Level-Ups + Angepinntes).
AUTODELETE_SWEEP_SECONDS = float(os.getenv("AUTODELETE_SWEEP_SECONDS", "30"))
# Wie viele Nachrichten der Sweep je Kanal und Runde ANSCHAUT. Vorher stand hier
# limit=None, also "die komplette Kanal-Historie" - alle 30 Sekunden. Das Problem:
# Nachrichten, die absichtlich BLEIBEN (angepinnt, Level-Up-Ansagen, Musik-Panel),
# werden nie geloescht und deshalb bei jeder Runde wieder mitgelesen. Der Aufwand
# waechst also dauerhaft mit, obwohl es nichts Neues zu tun gibt. Mit einer
# Obergrenze bleibt eine Runde guenstig; ein Rueckstand wird ueber mehrere Runden
# trotzdem vollstaendig abgebaut (jede Runde sieht die naechsten aelteren).
AUTODELETE_SWEEP_MAX = int(os.getenv("AUTODELETE_SWEEP_MAX", "300") or "300")

# Schutz aktiver Spiele vorm Auto-Loeschen: Solange ein Spiel laeuft (Blackjack,
# Crash/Keno/Roulette mit 'Nochmal'-Buttons, Casino-Menue, Quiz, Zahlenraten),
# darf seine Nachricht NICHT weggeraeumt werden - erst wenn keine Reaktion mehr
# kommt (View-Timeout / Runde vorbei). Die Spiel-Module melden ihre Nachrichten
# ueber protect_message() an und mit release_message() wieder ab. Nach dem
# Abmelden bleibt die Nachricht noch eine kurze Gnadenfrist sichtbar und wird
# dann geloescht.
PROTECT_RELEASE_GRACE = float(os.getenv("PROTECT_RELEASE_GRACE", "12"))

# KI-Feature ('Flo') initialisieren - liest ANTHROPIC_API_KEY etc. aus der .env.
# Ohne API-Key bleibt das Feature aus und der Bot laeuft wie gehabt weiter.
AI_ENABLED = ai.setup()
# Trigger: der Name "Flo" ODER ein Alias ("Florian", per BOT_ALIASES anpassbar) -
# als ganzes Wort irgendwo in der Nachricht. So reagiert Flo wie eine Alexa,
# sobald jemand "Flo" oder "Florian" schreibt.
# Die Ansprache haengt am SERVER (guildcfg 'praefix'), nicht mehr am Prozess:
# ai.py baut und cacht den Regex je Guild, hier wird er nur noch geholt. Frueher
# stand hier ein einziger, beim Import gebauter Regex - ein eigener Praefix je
# Server war damit unmoeglich.

# Musik-Feature initialisieren (YouTube via yt-dlp, Spotify-Aufloesung ueber die
# Spotify-API). Ohne yt-dlp/ffmpeg/PyNaCl bleibt es aus, der Bot laeuft weiter.
MUSIC_ENABLED = music.setup()
# Der Musik-Selbsttest kostet EINEN YouTube-Abruf und ein paar Zehntelsekunden
# ffmpeg beim Start. Wer das nicht will: MUSIK_SELBSTTEST=0 in der .env.
SELBSTTEST_MUSIK = (os.getenv("MUSIK_SELBSTTEST", "1") or "1").strip().lower() \
    not in ("0", "aus", "false", "nein")

# Spass-Features (jedes faellt einzeln aus, ohne den Rest zu stoeren):
#   economy  = Level & Flo Coins (XP fuers Schreiben/Voice, Shop, Daily)
#   games    = Mini-Games & Zufalls-Events (Quiz, Slot, Counting ...)
#   fun      = Chaos & Persoenlichkeit (Roast/Hype/Spruch, Reactions) - braucht KI
#   voicegags= Soundboard, TTS, Join-Sounds - braucht ffmpeg/PyNaCl wie die Musik
ECONOMY_ENABLED = economy.setup()
GAMES_ENABLED = games.setup()
FUN_ENABLED = fun.setup()
# Bilder: generieren (Pollinations, kostenlos) + Quote-Meme (Pillow). Bild-Lesen
# (Vision) laeuft ueber die KI und braucht daher AI_ENABLED.
MEDIA_ENABLED = media.setup()
# Kalorien-Analyse: Essensfotos im Kalorien-Channel automatisch analysieren.
FOOD_ENABLED = food.setup()
# Bayrisch/Oesterreichisch: Dialekt-Begruessungen + KI-Dialekt-Toggle.
BAYERN_ENABLED = bayern.setup() if AI_ENABLED else False
VOICE_GAGS_ENABLED = voicegags.setup()
# Casino (Blackjack, Crash, Keno, Roulette) - spielt mit den Flo Coins aus economy.
# Faellt aus, wenn economy aus ist (dort liegt der Coin-Topf).
CASINO_ENABLED = casino.setup()
# Moderation (Nachrichten loeschen / Purge). Faellt nie technisch aus - das noetige
# Recht 'Nachrichten verwalten' wird erst beim Befehl pro Nutzer/Bot geprueft.
MOD_ENABLED = moderation.setup()
# Wort-Zaehler ('Flo woerter <wort>'): zaehlt passiv jedes Wort auf dem Server,
# beim ersten Start liest ein Backfill die komplette History ein.
WORDS_ENABLED = words.setup()
GEHIRN_ENABLED = gehirn.setup()
# Admin-Befehle (nur OWNER_ID): Coins geben/nehmen/setzen, XP, Ansagen, Shop -
# im Server UND privat per DM. Andere bekommen in DMs keine Antwort.
ADMIN_ENABLED = admin.setup()
# Luxus-Shop ('Flo luxus'): Prestige-Coin-Senke von 15k bis 1 MILLIARDE
# (Level-Karten-Rahmen, Krone, Imperium) + DER THRON (Unikat, eroberbar).
LUXUS_ENABLED = luxus.setup()
# Coin-Handelsbuch ('Flo handel'): dokumentiert JEDE Coin-Bewegung (Casino,
# Spiele, Daily, Shop, Pay, ...) und zeigt sie als Statistik-Karte. Braucht
# economy (dort liegt der Coin-Topf).
HANDEL_ENABLED = handel.setup()
# Coin-Raub ('Flo steal @wer'): Heist auf fremde Coins - Erfolgschance, Strafe,
# Cooldown. Braucht economy (dort liegt der Coin-Topf).
STEAL_ENABLED = steal.setup()
# Arbeit ('Flo work'): Schichten mit Mini-Spielen (Wordle, Buchstabensalat,
# Rechnen, Safe, Sortieren) - der dritte Weg zu Coins neben Casino und Aktie,
# hier zaehlt Koennen statt Glueck. Dazu das WORT DES TAGES: ein Wettrennen um
# einen fetten Topf, das Flo dann rauslegt, wenn wirklich Leute im Voice sind.
# Braucht economy (dort liegt der Coin-Topf).
ARBEIT_ENABLED = arbeit.setup()
# Hinweis: oeffentliche Aktienkurse (Apple & Co.) gibt es bewusst nicht mehr -
# 'Flo aktie' ist ausschliesslich die EIGENE FloCorp-Aktie ($FLO), siehe floaktie.
# Terraria-Wiki ('Flo terraria <frage>'): beantwortet JEDE Terraria-Frage mit
# echten Wiki-Daten + Bildern (MediaWiki-API), auto-erkennt Terraria-Fragen.
TERRARIA_ENABLED = terraria.setup()
# Fahrender Haendler ('Flo haendler'): taucht einmal taeglich zu zufaelliger Zeit
# auf und verkauft/tauscht EXKLUSIVE Titel. Braucht economy (Coins + Inventar).
MERCHANT_ENABLED = merchant.setup()
# Monats-Lotto ('Flo lotto'): Zufalls-Jackpot in Millionen, Lospreis haengt am
# Jackpot (siehe lotto.PRICE_DIVISOR, Standard Jackpot/2000, gedeckelt),
# einmal im Monat Ziehung. Braucht economy (dort liegt der Coin-Topf).
LOTTO_ENABLED = lotto.setup()
# FloCorp-Aktie ('Flo floaktie'): Flos eigene Aktie ($FLO). Kurs steigt/faellt mit
# Kaeufen/Verkaeufen und der Voice-Aktivitaet; Aktionaere kassieren Voice-Dividende.
FLOAKTIE_ENABLED = floaktie.setup()
# Giveaways ('Flo giveaway'): ein Nutzer verlost EIGENE Coins. Flo fragt Einsatz,
# Grund und Dauer nacheinander ab; der Einsatz liegt bis zur Ziehung bei Flo.
GIVEAWAY_ENABLED = giveaway.setup()
# Kreide-Tafel ('Flo schulden'): merkt sich, wer wem etwas ueberwiesen hat, und
# haengt den Stand als Notiz an jede Zahlung. REIN informativ.
SCHULDEN_ENABLED = schulden.setup()
# Lokales Web-Panel (Port 9123): Server/User/Coins/Statistiken im Browser
# verwalten. Laeuft im Bot-Prozess, Start passiert in on_ready.
WEBPANEL_ENABLED = webpanel.setup()
# Profil-Lookup ('Flo check @wer'): Discord-Profil in voller Aufloesung, plus
# Flos eigener Namensverlauf (den gibt die Discord-API nicht her).
PROFIL_ENABLED = profil.setup()
# Umfragen ('Flo umfrage <Thema>'): echte Discord-Umfragen, die KI denkt sich die
# Antworten aus; ist eine vorbei, sagt Flo, was er vom Ergebnis haelt.
UMFRAGE_ENABLED = umfrage.setup()
# Playlists ('Flo playlist neu zocken'): eigene Wiedergabelisten je Server, per
# Assistent zusammengestellt. Gehoeren zur Musik (Schalter 'music').
PLAYLISTS_ENABLED = playlists.setup() if MUSIC_ENABLED else False
# Warteschlange, die einen Neustart ueberlebt: Flo kommt nach einem Update von
# selbst zurueck in den Kanal und spielt weiter, wo er war.
MUSIKZUSTAND_ENABLED = musikzustand.setup() if MUSIC_ENABLED else False
# Musik-Wrapped ('Flo wrapped'): Monatsstatistik und DJ des Monats.
MUSIKSTATS_ENABLED = musikstats.setup() if MUSIC_ENABLED else False
# Voice-Clips ('Flo clip'): Flo hoert in einer Musik-Sitzung mit (mit Ansage und
# Opt-out) und schneidet auf Zuruf die letzten 30 s bis 5 min als MP3. Haengt an
# der Musik: nur sie haelt eine Sitzung, in der zugehoert werden darf. Der
# Ausstieg ('flo clip nein', 🙅) gilt auch ohne Musik - gemerkt wird er immer.
CLIPS_ENABLED = clips.setup() if MUSIC_ENABLED else clips.nur_datenschutz()
# Flos Launen ('Flo laune'): eine Tagesstimmung, die Status und Ton faerbt.
LAUNEN_ENABLED = laune.setup()
# Er haelt nach: "morgen Pruefung" -> Flo fragt hinterher nach. Wer was ist,
# entscheidet die KI - ohne sie gibt es das nicht.
NACHHAKEN_ENABLED = nachhaken.setup() if AI_ENABLED else False
# Zitat der Woche: Rechtsklick -> "Als Zitat speichern", sonntags Abstimmung.
ZITATE_ENABLED = zitate.setup()
# Geburtstage ('Flo geburtstag 12.03.'): Flo gratuliert, mit Coins.
GEBURTSTAGE_ENABLED = geburtstage.setup()
# Laufzeit-Schalter: einzelne Funktionen per Panel an/aus (ueberlebt Neustarts).
features.setup()
# Einstellungen JE SERVER (Kanaele, Lautstaerke, Bayrisch, ...). Flo laeuft auf
# mehreren Servern; ohne eigenen Wert gilt weiterhin der Standard aus der .env.
guildcfg.setup()
# Welche Feature-Module beim Start geladen wurden - das Panel zeigt/schaltet nur
# geladene Module (nicht geladene brauchen einen Neustart). features.is_on(key)
# legt darueber die Laufzeit-Schalter.
FEATURE_LOADED = {
    "ki": AI_ENABLED, "music": MUSIC_ENABLED, "games": GAMES_ENABLED,
    "casino": CASINO_ENABLED, "economy": ECONOMY_ENABLED, "floaktie": FLOAKTIE_ENABLED,
    "lotto": LOTTO_ENABLED, "merchant": MERCHANT_ENABLED, "steal": STEAL_ENABLED,
    "giveaway": GIVEAWAY_ENABLED, "schulden": SCHULDEN_ENABLED,
    "handel": HANDEL_ENABLED, "luxus": LUXUS_ENABLED,
    "terraria": TERRARIA_ENABLED, "media": MEDIA_ENABLED, "food": FOOD_ENABLED,
    "gehirn": GEHIRN_ENABLED, "words": WORDS_ENABLED, "voice": VOICE_GAGS_ENABLED, "chaos": FUN_ENABLED,
    "mod": MOD_ENABLED, "bayern": BAYERN_ENABLED, "profil": PROFIL_ENABLED,
    "arbeit": ARBEIT_ENABLED, "umfrage": UMFRAGE_ENABLED,
    # Playlists, Radio, Abstimmung und Wrapped haengen am Schalter 'music'.
    "launen": LAUNEN_ENABLED, "nachhaken": NACHHAKEN_ENABLED,
    "zitate": ZITATE_ENABLED, "geburtstage": GEBURTSTAGE_ENABLED,
    "clips": CLIPS_ENABLED,
}

# Alle 'ich habe selbst geantwortet'-Sentinels an EINER Stelle.
#
# Seit basis.HANDLED ist das eigentlich nur noch EIN Objekt: die Module setzen
# ihr HANDLED alle darauf. Die Liste bleibt trotzdem stehen, und zwar bewusst -
# sie kostet nichts und faengt den Fall ab, dass ein Modul (etwa eine frisch
# abgetrennte Datei) doch wieder ein eigenes object() baut. Ohne diesen Fang
# faellt so eine Antwort unten in str(antwort)[:80], und das ist kein
# Schweigen, sondern ein Fehler auf einem nackten object().
#
# basis.HANDLED steht IMMER drin, auch wenn kein Modul geladen wurde.
_HANDLED_SENTINELS = (basis.HANDLED,) + tuple(
    getattr(modul, "HANDLED") for modul in (
        moderation, music, casino, games, economy, media, food, words, luxus,
        voicegags, terraria, merchant, lotto, floaktie, giveaway, schulden,
        steal, bayern, guildcfg, profil, arbeit, umfrage, playlists, musikstats,
        laune, nachhaken, zitate, geburtstage, clips)
    if getattr(modul, "HANDLED", None) is not None
    and getattr(modul, "HANDLED") is not basis.HANDLED
)

# So lange darf die Terraria-Auto-Antwort (Wiki + Zusammenfassung) brauchen,
# bevor die normale KI-Antwort uebernimmt.
TERRARIA_FRIST = 20.0

# Takt fuer Zufalls-Events (Sekunden). Bei jedem Tick zieht games.maybe_event mit
# kleiner Wahrscheinlichkeit (GAMES_EVENT_CHANCE) ein Event.
EVENT_INTERVAL_SECONDS = float(os.getenv("GAMES_EVENT_INTERVAL", "300"))
# Takt, in dem geprueft wird, ob der Haendler gerade ankommt/weiterzieht.
MERCHANT_TICK_SECONDS = float(os.getenv("MERCHANT_TICK_SECONDS", "60"))
# Takt, in dem das Lotto den Monatswechsel (= Ziehung) prueft. 6h -> auch beim
# Start eine sofortige Pruefung (seconds-Loop feuert die erste Runde direkt).
LOTTO_TICK_SECONDS = float(os.getenv("LOTTO_TICK_SECONDS", "21600"))
# Haelt nur die Uhr die Ziehung auf (gerade gestartet, Sprung - uhr.stabil),
# schaut Flo in diesem Takt nach, ob sie wieder stimmt, statt sechs Stunden
# bis zum naechsten Lotto-Takt zu warten.
LOTTO_NACHHOL_SEKUNDEN = 30.0
# Wort des Tages: alle 5 Minuten nachsehen, ob genug Leute im Voice sitzen.
# Bewusst kurz getaktet - der Moment, in dem der Call voll wird, soll nicht
# eine halbe Stunde ungenutzt verstreichen.
ARBEIT_TICK_SECONDS = float(os.getenv("ARBEIT_TICK_SECONDS", "300"))
# Wie oft Flo aus dem Mitgehoerten Fakten zieht. Bewusst selten: jeder Lauf
# kostet einen KI-Aufruf, und der Puffer muss erst voll genug sein, damit
# ueberhaupt Zusammenhang drinsteht.
GEHIRN_TICK_SECONDS = float(os.getenv("GEHIRN_TICK_SECONDS", "600"))
# Takt, in dem die FloCorp-Aktie die Server-Aktivitaet (Call + Streamer + Kameras
# + Nachrichten) misst und den Kurs bewegt. 60 s -> der Kurs steigt/faellt fast in
# Echtzeit sichtbar.
# Kurs-Takt: alle 20 s statt jede Minute - der Kurs wirkt dadurch deutlich
# lebendiger. Die Kurs-Konstanten sind PRO MINUTE gedacht, floaktie rechnet
# den Takt selbst herunter (dt), das Tagesverhalten bleibt also gleich.
STOCK_SAMPLE_SECONDS = float(os.getenv("FLOAKTIE_SAMPLE_SECONDS", "20"))
# Takt, in dem Giveaways auf Ablauf geprueft werden (Ziehung). 15 s -> die Ziehung
# passiert praktisch punktgenau zur angekuendigten Zeit.
GIVEAWAY_TICK_SECONDS = float(os.getenv("GIVEAWAY_TICK_SECONDS", "15"))
# Takt, in dem die Kreide-Tafel nach offenen Posten schaut. Gemahnt wird pro
# Person trotzdem nur einmal am Tag (SCHULDEN_MAHN_ABSTAND).
SCHULDEN_MAHN_SECONDS = float(os.getenv("SCHULDEN_MAHN_SECONDS", "3600"))
# Takt fuer das Server-Leben (Launen, Nachhaken, Zitat der Woche, Geburtstage,
# Musik-Wrapped). Jedes Modul entscheidet selbst, ob etwas faellig ist - eine
# Minute reicht, damit nichts merklich zu spaet kommt.
ALLTAG_TAKT = float(os.getenv("ALLTAG_TAKT", "60") or "60")
# So lange darf EIN Modul im Alltags-Takt brauchen (KI-Aufrufe gebuendelt,
# Bilder rendern, Posten). Haengt es laenger, wird es abgebrochen - sonst
# warteten alle anderen Module und jede weitere Runde mit.
ALLTAG_FRIST = 3 * ALLTAG_TAKT

# Module mit Knoepfen, die einen Neustart ueberleben (DYNAMISCHE_KNOEPFE) - in
# setup_hook angemeldet. Steht als Liste hier, damit der Test, der die Vorlagen
# auf Ueberschneidungen prueft, genau dieselben Module sieht.
DYNAMISCHE_MODULE = (lotto, floaktie, merchant, music, voicegags, giveaway, arbeit,
                     playlists, zitate, clips)

if "--once" in sys.argv:
    MODE = "once"
elif "--check" in sys.argv:
    MODE = "check"
else:
    MODE = "loop"

# Die Sprueche im Bot-Status. Vorher standen hier sanfte Kalenderweisheiten
# ("Geduld ist auch eine Stärke") - das Gegenteil der Figur, die im Chat alle
# zerlegt. Der Name WEISHEITEN bleibt, nur der Inhalt passt jetzt zu Flo.
WEISHEITEN = [
    "Hör auf zu starren und schreib endlich was.",
    "Einziger Bot hier, der was taugt.",
    "Frag mich was – aber was Gescheites.",
    "Heute schon wen beleidigt? Ich schon.",
    "Euer Server ist nur wegen mir erträglich.",
    "Die Antwort ist nein. Egal was du fragst.",
    "Ich les alles mit. Leider.",
    "Andere Bots sind nur Beilage.",
    "Wer mich pingt, kriegt eine gedrückt.",
    "Level 1 im Leben, Level 99 im Labern.",
]
# Wie oft der Status-Spruch wechselt. Vorher alle 10 s = 8.640 Presence-Updates
# am Tag fuer ein Detail, das kaum einer liest. status_loop laeuft trotzdem
# weiter im 10-s-Takt - er schreibt nebenbei den Namensverlauf weg.
STATUS_WECHSEL_SEKUNDEN = float(os.getenv("STATUS_WECHSEL_SEKUNDEN", "60") or "60")
# So lange gilt die Discord-Verbindung nach einem Aussetzer noch als wackelig
# (siehe FloBot.gateway_stabil). Nach einer Neuanmeldung sortiert discord.py
# erst noch Server und Voice-Zustaende ein - der Musik-Watchdog soll in diese
# Luecke nicht hineinreparieren.
GATEWAY_GNADE_SEKUNDEN = 30.0
# So lange nach einem einfachen RESUME kann eine Voice-Trennung noch vom
# Aussetzer stammen (siehe FloBot.gateway_wackelt): Discord spielt verpasste
# Events vor 'resumed' nach, ausgewertet werden sie aber erst Augenblicke danach.
GATEWAY_NACHLAUF_SEKUNDEN = 5.0

# Alle nachrichtengetriebenen Features brauchen die Message-Events + den Text.
_NEED_MESSAGES = any(
    [AI_ENABLED, MUSIC_ENABLED, FUN_ENABLED, ECONOMY_ENABLED, GAMES_ENABLED,
     VOICE_GAGS_ENABLED, CASINO_ENABLED, MOD_ENABLED, MEDIA_ENABLED, FOOD_ENABLED,
     WORDS_ENABLED, ADMIN_ENABLED, LUXUS_ENABLED, HANDEL_ENABLED,
     STEAL_ENABLED, TERRARIA_ENABLED,
     MERCHANT_ENABLED, LOTTO_ENABLED, FLOAKTIE_ENABLED, ARBEIT_ENABLED,
     PLAYLISTS_ENABLED, MUSIKSTATS_ENABLED, LAUNEN_ENABLED, NACHHAKEN_ENABLED,
     ZITATE_ENABLED, GEBURTSTAGE_ENABLED, CLIPS_ENABLED]
)
intents = discord.Intents.none()
intents.guilds = True
if _NEED_MESSAGES or AUTODELETE_CHANNEL_IDS:
    # guild_messages: noetig, um Nachrichten-Events ueberhaupt zu EMPFANGEN
    # (sonst feuert on_message nie). Ist KEIN privilegiertes Intent.
    intents.guild_messages = True
    # dm_messages: Privatnachrichten empfangen (Owner-DM-Steuerung). Der
    # Nachrichten-TEXT ist in DMs immer verfuegbar, das privilegierte
    # message_content-Intent gilt nur fuer Server-Nachrichten.
    intents.dm_messages = True
if _NEED_MESSAGES:
    # message_content: noetig, um den TEXT der Nachricht zu lesen. Privilegiert -
    # muss zusaetzlich im Discord Developer Portal aktiviert sein.
    intents.message_content = True
if MUSIC_ENABLED or VOICE_GAGS_ENABLED or ECONOMY_ENABLED or CLIPS_ENABLED:
    # voice_states: noetig, um zu sehen, wer in welchem Sprachkanal steckt
    # (Musik, Soundboard/Join-Sounds, Voice-XP, wer clippen darf). Nicht
    # privilegiert.
    intents.voice_states = True


def _split_message(text, limit = 1900):
    """Zerlegt lange KI-Antworten in Discord-taugliche Stuecke (<2000 Zeichen)."""
    text = text.strip() or "..."
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    chunks.append(text)
    return chunks


# Nur der BEFEHL, nicht der Satzanfang. Vorher reichte "^hilfe\b": "Flo hilfe
# mir mal mit Mathe" bekam das Hilfe-Menue statt einer Antwort. Erlaubt sind
# Fuellwoerter und Satzzeichen - und eine Kategorie dahinter ("hilfe musik"),
# die zeigt dann direkt diese Seite (siehe _help_category_key).
_HELP_RE = re.compile(
    r"^(?:(?:hilfe|help|befehle|commands?|men[uü])(?:\s+(?:bitte|pls|please|mal|flo|nochmal))*"
    r"|was kannst du(?:\s+(?:alles|so|eigentlich|ueberhaupt|überhaupt))*)\s*[?.!]*$",
    re.IGNORECASE)


def _korrigiert(content, norm):
    """Setzt die Tippfehler-Korrektur in den ORIGINALtext - nur das erste
    Befehlswort wird getauscht.

    Vorher wurde der Text aus 'Botname + korrigierter Rest' neu gebaut. Der
    Rest kam aber aus strip_lead, und das entfernt ALLE Erwaehnungen: nach
    "Flo zahlen @Bob 100" (-> 'zahle') stand kein @Bob mehr im Text, und jedes
    Modul, das sein Ziel ueber basis.erstes_ziel sucht, fand niemanden."""
    rest = ai.strip_lead(content).split()
    neu = (norm or "").split()
    if not rest or not neu:
        return f"{ai.bot_name()} {norm}"
    treffer = re.search(rf"(?<![\w@]){re.escape(rest[0])}(?!\w)", content)
    if treffer is None:
        return f"{ai.bot_name()} {norm}"
    return content[:treffer.start()] + neu[0] + content[treffer.end():]


def _is_help(content):
    """True, wenn jemand 'Flo hilfe' / 'Florian befehle' o. Ae. schreibt."""
    return bool(_HELP_RE.match(ai.strip_lead(content)))


# 'Flo moderation' / 'Flo musik' o. Ae. -> direkt die passende Hilfe-Kategorie
# statt einer KI-Antwort. Nur Woerter, die KEIN anderes Modul als Befehl nutzt
# ('spiele' fehlt bewusst - das ist der Musik-Play-Befehl; 'casino' oeffnet den
# Casino-Hub; 'woerter' die Top-Liste).
_HELP_CATEGORY_ALIASES = {
    "moderation": "mod", "mod": "mod",
    "musik": "musik", "music": "musik",
    "bilder": "bilder", "voice": "voice",
    "economy": "economy",
}


def _help_category_key(content):
    """Kategorie-Schluessel, wenn die Nachricht NUR aus einem Kategorie-Wort
    besteht ('Flo moderation?') - auch mit 'hilfe' davor ('Flo hilfe musik').
    Sonst None.

    Nach einem ausdruecklichen 'hilfe' auch jede andere aktive Seite unter
    ihrem Schluessel ('Flo hilfe playlist', 'Flo hilfe leben') - davor oder
    dahinter ('Flo playlist hilfe' hielt playlists sonst fuer die Liste
    'hilfe': "gibt's hier nicht"). OHNE 'hilfe' bleiben 'playlist' & Co.
    Befehle - deshalb kein Alias fuer sie."""
    word = ai.strip_lead(content).lower().strip(" ?!.,")
    ohne = re.sub(r"^(?:hilfe|help)\s+", "", word)
    if ohne in _HELP_CATEGORY_ALIASES:
        return _HELP_CATEGORY_ALIASES[ohne]
    if ohne == word:
        ohne = re.sub(r"\s+(?:hilfe|help|anleitung)$", "", word)
        if ohne != word and ohne in _HELP_CATEGORY_ALIASES:
            return _HELP_CATEGORY_ALIASES[ohne]
    if ohne != word and any(k == ohne for k, _e, _l in client._help_categories()):
        return ohne
    return None


# --- Neustart (nur Bot-Besitzer) -----------------------------------------
# Nur der nackte Befehl: "Flo neustart von windows ist nervig" ist Gerede und
# bekam bisher die Neustart-Abfrage (bzw. "Nur mein Besitzer darf ...").
_RESTART_RE = re.compile(
    r"^(?:restart|reboot|neustart\w*|neu\s*starten?|neue?\s*starten?|starte?\s+neu)"
    r"(?:\s+(?:bitte|pls|mal|jetzt|dich|flo))*\s*[?.!]*$",
    re.IGNORECASE,
)


def _is_restart(content):
    """True bei 'Flo restart' / 'Flo neustarten' / 'Flo neu starten' usw."""
    return bool(_RESTART_RE.match(ai.strip_lead(content)))


class RestartConfirmView(discord.ui.View):
    """Sicherheitsabfrage vor dem Neustart - nur der Bot-Besitzer darf klicken."""

    def __init__(self, owner_id):
        super().__init__(timeout=30)
        self.owner_id = owner_id
        self.message = None

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Nur mein Besitzer darf mich neu starten.", ephemeral=True)
        return False

    @discord.ui.button(label="Ja, neu starten", emoji="🔄", style=discord.ButtonStyle.danger)
    async def _yes(self, interaction, _b):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="🔄 Neustart läuft …",
                description="Bin gleich wieder da. Moment …",
                color=discord.Color.orange()),
            view=self)
        log.warning("Neustart angefordert von %s (%s).",
                    interaction.user, interaction.user.id)
        self.stop()
        client._spawn(client._restart_bot())

    @discord.ui.button(label="Abbrechen", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def _no(self, interaction, _b):
        await interaction.response.edit_message(
            embed=discord.Embed(
                title="Abgebrochen",
                description="Kein Neustart – alles bleibt, wie es ist.",
                color=discord.Color.greyple()),
            view=None)
        self.stop()

    async def on_timeout(self):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


# --- Interaktives Hilfe-Menue --------------------------------------------
# Hilfe-Inhalte: (Titel, Farbe, [(befehl, kurz-beschreibung), ...]).
# Bewusst KOMPAKT - die Details stecken im gerenderten Bild, nicht im Text.
_HELP_DATA = {
    "musik": ("Musik", 0x1DB954, [
        ("flo spiel <song/link>", "YouTube & Spotify abspielen"),
        ("flo mach mal <song> an", "geht auch locker: leg/hau/pack … auf/raus"),
        ("flo spiel random", "Genre wählen 🎲 → zufälliger Song"),
        ("flo lyrics [song]", "Songtext (auch per 🎤-Button am Panel)"),
        ("flo skip · pause · weiter · stop", "Steuerung (oder die Buttons)"),
        ("flo nochmal [n]", "letzten Song nochmal (auch `nochmal nummer 3`)"),
        ("flo loop 3 · loop aus", "aktuellen Song wiederholen (auch 🔁 am Panel)"),
        ("flo history", "Verlauf der gespielten Songs – anklickbar"),
        ("flo queue", "Warteschlange zeigen"),
        ("flo lautstärke 50", "Lautstärke setzen"),
        ("flo join · leave", "Voice rein / raus"),
    ]),
    # Eigene Kategorie statt noch mehr Zeilen bei Musik: die Musik-Karte soll
    # nicht hoeher werden, und 'playlist' ist ein Befehl - deshalb auch kein
    # Kategorie-Alias (siehe _HELP_CATEGORY_ALIASES).
    "playlist": ("Playlists & Radio", 0x1ABC9C, [
        ("flo playlist neu <name>", "Playlist bauen – Songs & Links reinkippen, dann 'fertig'"),
        ("flo playlist <name>", "abspielen (· mix = gemischt · zeig = alle Songs)"),
        ("flo playlists", "alle Playlists des Servers"),
        ("flo playlist <name> dazu · löschen",
         "erweitern · raus 3 · umbenennen – Ersteller & Mods"),
        ("flo queue speichern <name>", "aktuelle Warteschlange als Playlist"),
        ("flo radio · radio aus", "📻 Endlos-Radio: Schlange leer → Flo spielt Ähnliches"),
        ("flo skip", "ab 3 Leuten wird abgestimmt (Wünscher & Mods direkt)"),
        ("flo wrapped", "🎧 Top-Songs & DJ des Monats (· letzter monat) – am 1. postet Flo selbst"),
    ]),
    "spiele": ("Spiele", 0xE67E22, [
        ("flo quiz", "Quizfrage - Erster gewinnt 50 Coins"),
        ("flo zahlenraten", "1-100 erraten, schnell = mehr Coins"),
        ("flo würfel 2d6", "Würfeln (ohne Einsatz)"),
        ("flo mathe 100", "Kopfrechnen: richtig = x2"),
        ("flo reaktion 100", "Reaktionstest: schnell = bis x2,5"),
        ("flo anagramm 100", "Wort entwirren: richtig = x3"),
        ("flo quizduell @wer 100", "Quiz-Duell - Pot an den Schnellsten"),
        ("flo ssp @wer 100", "Schere-Stein-Papier ums Geld"),
        ("flo ssp schere", "SSP gegen Flo (+10 bei Sieg)"),
    ]),
    "economy": ("Level & Coins", 0xF1C40F, [
        ("flo level · top", "Level-Karte & Bestenliste"),
        ("flo reichste", "🤑 Geld-Rangliste (wer am meisten Coins hat)"),
        ("flo daily", "Tagesbonus + Streak"),
        ("flo coins · pay @wer 1k", "Kontostand & überweisen (1k = 1000)"),
        ("flo shop · kaufen 3", "Tages-Titel (2 Uhr neu, Legendary wird ausgerufen)"),
        ("flo inventar · titel <name>", "Titel verwalten & anlegen"),
        ("flo luxus · thron", "Prestige bis 1 MILLIARDE & DER THRON"),
        ("flo handel [@wer]", "Coin-Handelsbuch: alle Transaktionen als Statistik"),
        ("flo schulden · schulden @wer", "🧾 Kreide-Tafel: wer wem was überwiesen hat"),
        ("flo steal @wer", "Coin-Raub: 🥷 klau Coins (Cooldown, Risiko!)"),
        ("flo händler", "🛒 fahrender Händler: exklusive Titel kaufen & tauschen"),
        ("flo lotto · lotto kauf 5", "🎰 Monats-Jackpot in Millionen - Lose kaufen"),
        ("flo aktie · aktie kauf 10 · aktie verkauf alles", "📈 FloCorp-Aktie ($FLO) handeln + Voice-Dividende"),
        ("flo aktienkurs · aktie top", "📊 Kursverlauf als Chart (1 Tag/7 Tage/…) & Aktionäre"),
        ("flo giveaway", "🎉 eigene Coins verlosen - Flo fragt Einsatz, Grund & Dauer ab"),
    ]),
    "terraria": ("Terraria", 0x8DB360, [
        ("flo terraria <frage>", "alles aus dem Terraria-Wiki - mit Bildern"),
        ("flo terraria Plantera", "Boss/Item/Biom nachschlagen (🔎-Button für mehr)"),
        ("flo terraria random", "🎲 zufällige Seite - lass dich überraschen"),
        ("flo terraria bosse · waffen · items", "Kategorie-Zufall (auch npcs/erze/biome …)"),
        ("flo <terraria-frage>", "Flo erkennt Terraria-Fragen auch ohne Prefix"),
    ]),
    "casino": ("Casino", 0xE91E63, [
        ("flo casino", "Übersicht - alles per Button"),
        ("flo blackjack 100", "17+4: Karte / Stand / Double"),
        ("flo mines 100 [bomben]", "Diamanten sammeln, vor der Bombe raus"),
        ("flo roulette 100 rot", "Kessel dreht, Kugel entscheidet"),
        ("flo crash 100 2.0", "Rakete - rechtzeitig aussteigen"),
        ("flo slots 100 · keno 100 3 7", "Automat & Zahlen-Lotto"),
        ("flo rad 100 · rubbellos 100", "Glücksrad & Rubbellos"),
        ("flo hilo 100", "Höher/Tiefer - Serie aufbauen, Cashout"),
        ("flo tower 100", "Turm hochklettern, Falle meiden"),
        ("flo sieben 100 unter", "2 Würfel: unter / über / genau 7"),
        ("flo baccarat 100 bank", "Spieler, Bank oder Tie (x8)"),
        ("flo don 100", "Doppelt oder nichts - wie weit gehst du?"),
        ("flo duell @wer 100 · stats", "Münz-Duell & deine Bilanz"),
    ]),
    "wörter": ("Wörter", 0x5794F2, [
        ("flo wörter pizza", "wie oft schon gesagt + Top-Sager"),
        ("flo wörter", "Top 15 des Servers als Bild"),
    ]),
    "chaos": ("Chaos", 0x9B59B6, [
        ("flo roast @wer · hype @wer", "austeilen oder abfeiern"),
        ("flo rate @wer · rizz @wer", "0-100 Bewertung mit Spruch"),
        ("flo spruch · horoskop", "Weisheit & Tages-Horoskop"),
        ("flo umfrage <thema>", "🗳️ echte Umfrage – Flo denkt sich die Antworten aus"),
        ("flo umfrage Frage? | A | B", "Umfrage genau so, wie du sie schreibst"),
    ]),
    "bilder": ("Bilder", 0x9B7BE0, [
        ("flo male <was>", "Bild generieren (gratis)"),
        ("flo quote [@wer] <text>", "Quote-Meme - für dich, @wen oder als Reply"),
        ("flo kalorien + Bild", "Essen analysieren"),
        ("Bild anhängen + Frage", "Flo schaut sich Bilder an"),
    ]),
    "voice": ("Voice", 0x1ABC9C, [
        ("flo soundboard", "Sound-Knöpfe + Server- & Discord-Sounds (über der Musik)"),
        ("flo sound <name>", "einzelnen Sound abspielen (auch Discords eigene)"),
        ("flo sprich <text>", "Text-to-Speech im Voice"),
        ("flo clip", "🎬 die letzten 30 s · 1 min · 5 min aus dem Voice als MP3"),
        ("flo clip 1m @wer", "direkt: Länge und nur eine Person"),
        ("flo clips", "🔥 die besten Clips der Woche (· monat)"),
        ("flo clip nein · ja", "nicht mitgeschnitten werden · wieder rein"),
        ("flo clip an · aus", "Flo hört mit · Mikro aus, Puffer weg"),
    ]),
    "mod": ("Moderation", 0xED4245, [
        ("flo lösch 20 · nuke", "aufräumen (Gepinntes bleibt)"),
        ("flo warn @wer <grund>", "verwarnen (3x = Auto-Timeout)"),
        ("flo timeout @wer 10m", "stummschalten"),
        ("flo kick · ban @wer", "rauswerfen / sperren"),
        ("flo unwarn · untimeout · unban", "alles wieder zurücknehmen"),
    ]),
    "ki": ("KI", 0x5865F2, [
        ("flo <frage>", "einfach fragen - mit Kontext & Bildern"),
        ("Rechtsklick → Apps → Flo, sag was dazu", "Flo kommentiert eine Nachricht"),
        ("Rechtsklick → Apps → Roasten", "Flo roastet eine Person"),
        ("flo bayrisch an / aus", "Dialekt-Modus"),
        ("flo gedaechtnis", "was Flo ueber dich weiss"),
        ("flo vergiss mich", "loescht alles davon"),
    ]),
    # Wie 'playlist': eine eigene Karte, und kein Alias - 'zitate' und
    # 'geburtstage' sind selbst Befehle.
    "leben": ("Server-Leben", 0xE84393, [
        ("flo laune", "wie Flo heute drauf ist – und wer schuld ist"),
        ("flo nachhaken aus · an", "Flo merkt sich 'morgen Prüfung' und fragt nach"),
        ("Rechtsklick → Apps → Als Zitat speichern", "Kandidat fürs Zitat der Woche"),
        ("flo zitate · zitat der woche", "Kandidaten & letzter Sieger – sonntags Abstimmung"),
        ("flo geburtstag 12.03.", "eintragen (ohne Datum: zeigen · löschen) – mit Coins"),
        ("flo geburtstage", "die nächsten Geburtstage hier"),
    ]),
    "arbeit": ("Arbeit", 0x2E86C1, [
        ("flo work", "Schicht antreten - Können statt Glück"),
        ("flo work liste", "welche Schichten es gibt"),
        ("flo work wordle", "gezielt eine bestimmte Schicht"),
        ("flo lohnzettel", "deine Bilanz: Schichten, Serie, Verdienst"),
        ("flo arbeit top · werk", "Arbeits-Rangliste"),
        ("flo wordle", "Wort des Tages - wer zuerst knackt, kassiert"),
    ]),
    "profil": ("Profil", 0x95A5A6, [
        ("flo check @wer", "ganzes Profil mit Namensverlauf"),
        ("flo avatar @wer", "Profilbild in voller Größe (4096 px)"),
        ("flo banner @wer", "nur das Banner"),
    ]),
    "einstellungen": ("Einstellungen", 0x7F8C8D, [
        ("flo einstellungen", "alles anzeigen (nur Admins)"),
        ("flo einstellung <name> <wert>", "für diesen Server setzen"),
        ("flo einstellung <name> standard", "zurück auf den Standard"),
    ]),
}
# Zeilen, die nur gelten, solange IHR Modul geladen ist - die Seite selbst
# erscheint schon, wenn eins davon laeuft (siehe _help_categories). Sonst
# stuende 'flo nachhaken' auf einem Server ohne KI in der Hilfe, oder 'flo
# wrapped', solange es nur Playlists gibt - und beides fiele zur KI durch.
# Schluessel: der Befehl wie in _HELP_DATA, Wert: der Schalter hier in bot.py
# (erst beim Aufruf gelesen - Tests und --check stellen ihn um).
_HELP_ZEILE_BRAUCHT = {
    "flo playlist neu <name>": "PLAYLISTS_ENABLED",
    "flo playlist <name>": "PLAYLISTS_ENABLED",
    "flo playlists": "PLAYLISTS_ENABLED",
    "flo playlist <name> dazu · löschen": "PLAYLISTS_ENABLED",
    "flo queue speichern <name>": "PLAYLISTS_ENABLED",
    "flo wrapped": "MUSIKSTATS_ENABLED",
    "flo laune": "LAUNEN_ENABLED",
    "flo nachhaken aus · an": "NACHHAKEN_ENABLED",
    "Rechtsklick → Apps → Als Zitat speichern": "ZITATE_ENABLED",
    "flo zitate · zitat der woche": "ZITATE_ENABLED",
    "flo geburtstag 12.03.": "GEBURTSTAGE_ENABLED",
    "flo geburtstage": "GEBURTSTAGE_ENABLED",
    # Die Voice-Seite traegt zwei Module: das Soundboard (voicegags) und die
    # Clips. Jede Zeile nur, solange ihr Modul laeuft.
    "flo soundboard": "VOICE_GAGS_ENABLED",
    "flo sound <name>": "VOICE_GAGS_ENABLED",
    "flo sprich <text>": "VOICE_GAGS_ENABLED",
    "flo clip": "CLIPS_ENABLED",
    "flo clip 1m @wer": "CLIPS_ENABLED",
    "flo clips": "CLIPS_ENABLED",
    "flo clip nein · ja": "CLIPS_ENABLED",
    "flo clip an · aus": "CLIPS_ENABLED",
}


def _hilfe_eintraege(key):
    """Die Zeilen einer Hilfe-Seite ohne die, deren Modul nicht geladen ist."""
    _titel, _farbe, eintraege = _HELP_DATA[key]
    schalter = globals()
    return [(befehl, was) for befehl, was in eintraege
            if schalter.get(_HELP_ZEILE_BRAUCHT.get(befehl, ""), True)]


# Kurz-Hinweise fuer die Uebersichts-Karte.
_HELP_HINTS = {
    "musik": "spiel · skip · queue · history",
    "playlist": "playlist · radio · wrapped",
    "spiele": "quiz · mathe · duelle",
    "economy": "level · daily · shop · händler · lotto", "casino": "13 Spiele · stats",
    "wörter": "wörter <wort>",
    "terraria": "alles aus dem Wiki",
    "chaos": "roast · rate · umfrage",
    "bilder": "male · quote · kalorien", "voice": "sounds · sprich · clip",
    "mod": "lösch · warn · ban", "ki": "einfach fragen · gedächtnis",
    "leben": "laune · zitate · geburtstag",
    "arbeit": "work · lohnzettel · wordle", "profil": "check · avatar · banner",
    "einstellungen": "nur Admins",
}


def _hilfe_hinweis(key):
    """Die Kurzzeile einer Kategorie (Uebersicht, Menue). Die Voice-Seite nennt
    nur, was hier laeuft: ohne Clips versprach sie 'clip', und der Befehl
    sagte dann 'Clips sind aus' - ohne Soundboard dasselbe mit 'sounds'."""
    if key == "voice":
        teile = (["sounds", "sprich"] if VOICE_GAGS_ENABLED else []) + (
            ["clip"] if CLIPS_ENABLED else [])
        return " · ".join(teile)
    return _HELP_HINTS.get(key, "")


def _rgb(farbe):
    return ((farbe >> 16) & 0xFF, (farbe >> 8) & 0xFF, farbe & 0xFF)


_FLO_WORT_RE = re.compile(r"\bflo\b")


def _hilfe_befehle(key):
    """Die Befehle einer Kategorie zum KOPIEREN - mit dem Namen, den Flo auf
    diesem Server hat (auf der Karte steht immer 'flo')."""
    name = ai.bot_name().lower()
    return "\n".join(f"`{_FLO_WORT_RE.sub(name, befehl)}` – {was}"
                      for befehl, was in _hilfe_eintraege(key))


class HilfeAuswahl(discord.ui.DynamicItem[discord.ui.Select],
                   template=r"flo:hilfe:auswahl"):
    """Das Kategorie-Menue der Hilfe.

    Ein DynamicItem, weil Hilfe-Nachrichten stehen bleiben: das alte Menue war
    nach drei Minuten oder einem Neustart tot ("Interaktion fehlgeschlagen")."""

    def __init__(self, aktiv=None):
        optionen = [discord.SelectOption(label="Übersicht", value="_uebersicht",
                                         emoji="🏠", default=aktiv is None)]
        for key, emoji, label in client._help_categories()[:24]:
            optionen.append(discord.SelectOption(
                label=label, value=key, emoji=emoji, default=key == aktiv,
                description=(_hilfe_hinweis(key) or None)))
        super().__init__(discord.ui.Select(
            custom_id="flo:hilfe:auswahl", options=optionen,
            placeholder="Kategorie wählen – die Seite siehst nur du"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction):
        await client._hilfe_zeigen(interaction, (self.item.values or [None])[0])


class HelpView(discord.ui.LayoutView):
    """Das Hilfe-Menue (Components V2): Karte + EIN Kategorie-Menue.

    Vorher zwoelf Knoepfe, die die OEFFENTLICHE Nachricht fuer alle
    umblaetterten - klickte einer 'Casino', sah der naechste statt der
    Uebersicht das Casino. Jetzt bekommt jeder seine Seite privat, und unter
    der Karte stehen die Befehle noch einmal als Text zum Kopieren.

    timeout=None und NIE stop(): stop() nimmt die DynamicItem-Vorlage global
    aus dem Register (discord.py ViewStore.remove_view)."""

    def __init__(self, key=None, *, bild=None):
        super().__init__(timeout=None)
        name = ai.bot_name()
        if key in _HELP_DATA:
            titel, farbe, _eintraege = _HELP_DATA[key]
            kopf = f"## {titel}"
        else:
            key, farbe = None, 0x5865F2
            kopf = (f"## 🤖 {name} – Hilfe\n"
                    "Kategorie unten wählen – die Seite siehst nur du.")
        teile = [discord.ui.TextDisplay(kopf)]
        if bild:
            teile.append(discord.ui.MediaGallery(
                discord.MediaGalleryItem(f"attachment://{bild}")))
        if key is not None:
            teile.append(discord.ui.TextDisplay(_hilfe_befehle(key)))
        teile.append(discord.ui.ActionRow(HilfeAuswahl(key)))
        self.add_item(discord.ui.Container(*teile, accent_colour=farbe))


# Was Flo auf einem Server darf - aus den Rechten gebaut statt als Zauberzahl.
# Die alte Zahl (1099511704614) kannte weder Voice noch Reaktionen, Bilder,
# Rollen, Soundboard oder Umfragen: wer Flo damit einlud, bekam einen Bot, bei
# dem die Haelfte still scheiterte.
EINLADE_RECHTE = discord.Permissions(
    view_channel=True, send_messages=True, read_message_history=True,
    embed_links=True, attach_files=True, add_reactions=True,
    use_external_emojis=True, send_polls=True,
    manage_guild=True,        # Server-Icon (Tages-/Jahreszeit)
    manage_messages=True,     # Auto-Loeschen, Purge
    manage_roles=True,        # Titel-Rollen aus dem Shop
    kick_members=True, ban_members=True, moderate_members=True,
    connect=True, speak=True, use_voice_activation=True,
    use_soundboard=True, use_external_sounds=True,
    set_voice_channel_status=True,   # "🎵 Titel" am Sprachkanal
)


def invite_url():
    """OAuth2-Einladungslink mit den noetigen Rechten.

    Scope applications.commands dazu: ohne ihn gibt es die Rechtsklick-Befehle
    ("Flo, sag was dazu", "Roasten") auf dem Server nicht. Wer Flo frueher
    eingeladen hat, laedt ihn mit diesem Link einfach noch einmal ein - das
    ergaenzt nur Rechte, es wirft nichts raus."""
    return discord.utils.oauth_url(
        APPLICATION_ID or "0", permissions=EINLADE_RECHTE,
        scopes=("bot", "applications.commands"))


#: Datei, deren Alter der Docker-HEALTHCHECK prueft. Bewusst NICHT im
#: Datenordner: der ist vom Host eingehaengt und soll nur Daten enthalten.
HERZSCHLAG_DATEI = Path(os.getenv("FLO_HERZSCHLAG", "/tmp/flo-herzschlag"))


def _herzschlag(client):
    """Schreibt die Uhrzeit - aber nur, wenn Flo WIRKLICH verbunden ist. Ein
    Prozess, der laeuft, aber seit Minuten keine Verbindung zu Discord hat,
    soll im Healthcheck als krank auffallen."""
    try:
        latenz = client.latency
        if client.is_closed() or not client.is_ready() or latenz != latenz \
                or latenz == float("inf"):
            return
        HERZSCHLAG_DATEI.write_text(f"{time.time():.0f}\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 - Deko, darf nie den Status-Takt stoeren
        pass


def _task_fehler_melden(task):
    """Ein nebenher gestarteter Task ist mit einer Ausnahme geendet - sofort ins
    Log, mit dem Namen der Aufgabe. Sonst meldet asyncio das erst, wenn der
    Task eingesammelt wird, und dann ohne Hinweis, wer ihn gestartet hat."""
    if task.cancelled():
        return
    fehler = task.exception()
    if fehler is not None:
        log.error("Hintergrund-Aufgabe %s ist gescheitert: %s: %s",
                  task.get_coro().__qualname__ if task.get_coro() else "?",
                  type(fehler).__name__, fehler, exc_info=fehler)


def _rolle_erwaehnt(message, content):
    """Wurde Flos eigene Bot-Rolle erwaehnt statt Flo selbst?

    Tippt man '@Flo', bietet Discord neben dem Bot auch seine gleichnamige
    Rolle an. Wer die erwischt, schreibt '<@&ROLLE> wie gehts' - kein Name im
    Text, der Bot nicht in message.mentions. Flo blieb dann komplett stumm.
    Geprueft wird auch der Text selbst: ist die Rolle fuer den Absender nicht
    erwaehnbar, fehlt sie in role_mentions, steht aber trotzdem im Text."""
    rolle = getattr(getattr(message, "guild", None), "self_role", None)
    if rolle is None:
        return False
    if rolle in (getattr(message, "role_mentions", None) or []):
        return True
    return f"<@&{rolle.id}>" in (content or "")


def _ist_notlage(content):
    """Ein Notsignal in der Nachricht? (ai.FloAI._NOTLAGE_RE)

    Darauf reagiert keine Automatik - weder eine Laune noch eine Nachfrage.
    Im Zweifel (die Pruefung selbst scheitert) gilt es als Notlage: dann
    schweigt die Automatik lieber einmal zu viel."""
    try:
        return ai.instance.ist_notlage(content)
    except Exception:  # noqa: BLE001
        log.exception("Notlagen-Pruefung fehlgeschlagen - Automatik bleibt still")
        return True


@contextlib.asynccontextmanager
async def _tippen(channel):
    """'Flo tippt ...' - aber so, dass es nie eine Antwort verhindert.

    discord.py schickt beim Betreten von typing() erst eine Anfrage an Discord
    und wirft, wenn die scheitert (5xx, Netz, fehlendes Recht). Stand das wie
    bisher VOR dem try, flog die Ausnahme aus on_message heraus, und der Nutzer
    bekam gar nichts - nur on_error schrieb etwas ins Log. Die Anzeige ist
    Deko: faellt sie aus, antwortet Flo eben ohne."""
    cm = None
    try:
        cm = channel.typing()
        # Hoechstens 2 s: bei einem Discord-5xx wiederholt discord.py selbst
        # fuenfmal (1+3+5+7+9 s) - so lange hing sonst die fertige Antwort.
        await asyncio.wait_for(cm.__aenter__(), 2)
    except Exception as exc:  # noqa: BLE001 - Deko darf nie die Antwort kosten
        log.warning("KI-Fehler: Tipp-Anzeige gescheitert (%s: %s) - antworte trotzdem.",
                    type(exc).__name__, exc)
        cm = None
    try:
        yield
    finally:
        if cm is not None:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def _first_image_url(message):
    """URL des ersten Bildes - im Anhang der Nachricht ODER in der Nachricht,
    auf die geantwortet wurde. Sonst None (dann normale Text-KI)."""
    def _scan(msg):
        for att in getattr(msg, "attachments", None) or []:
            ct = (att.content_type or "").lower()
            if ct.startswith("image/") or att.filename.lower().endswith(_IMAGE_EXTS):
                return att.url
        return None
    url = _scan(message)
    if url:
        return url
    ref = message.reference.resolved if message.reference is not None else None
    if isinstance(ref, discord.Message):
        return _scan(ref)
    return None


# Taeglich um 02:00 (Europe/Berlin) wuerfelt der Flo Shop seine Titelauswahl neu.
# tasks.loop(time=...) feuert exakt zur angegebenen Ortszeit; bei mehreren
# Reconnects schuetzt is_running() vor doppeltem Start.
SHOP_REFRESH_TIME = dtime(hour=2, minute=0, tzinfo=TIMEZONE)
# Wann Flo an den Tagesbonus erinnert - nur auf Servern, die das eingeschaltet
# haben (guildcfg 'daily_erinnerung', Standard aus).
DAILY_REMIND_TIME = dtime(
    hour=int(os.getenv("DAILY_REMIND_HOUR", "18") or "18"), minute=0, tzinfo=TIMEZONE)


class FloBot(discord.Client):
    """Der Bot als Klasse: Event-Handler, Hintergrund-Loops und Hilfslogik als
    Methoden, der veraenderliche Zustand als Instanzattribute."""

    def __init__(self, **options):
        super().__init__(**options)
        # Merkt sich JE SERVER das zuletzt gesetzte Bild, damit nicht unnoetig
        # editiert wird (Discord limitiert Server-Aenderungen).
        self._current_filename = {}
        self._weisheit_index = 0
        # monotonic des letzten Status-Wechsels (-inf: gleich beim ersten Takt).
        self._status_gewechselt = float("-inf")
        # Zustand der Gateway-Verbindung (siehe gateway_stabil): seit wann sie
        # weg ist (None = steht) und wann sie zuletzt zurueckkam.
        self._gateway_weg_seit = None
        self._gateway_zurueck_um = float("-inf")
        # ... und wann zuletzt per NEUANMELDUNG statt per Resume (gateway_wackelt).
        self._gateway_neu_angemeldet_um = float("-inf")
        # Zwischenspeicher der gerenderten Hilfe-Karten (PNG je Kategorie).
        self._help_png_cache = {}
        # Schutz aktiver Spiele vorm Auto-Loeschen (siehe PROTECT_RELEASE_GRACE oben).
        self._protected_msg_ids = set()   # IDs aktiver Spiel-Nachrichten (nicht loeschen)
        self._releasing_ids = set()       # laufen gerade durch ihre Gnadenfrist
        # Giveaway-Knoepfe nur einmal pro Prozess anmelden (on_ready feuert auch
        # bei jedem Reconnect).
        self._giveaway_views_ready = False
        # Dasselbe fuer die Rate-Knoepfe einer laufenden Wordle-Runde.
        self._arbeit_views_ready = False
        # Und fuer die Selbsttests von KI und Musik (siehe _selbsttests_starten).
        self._selbsttest_gelaufen = False
        # Holt eine Lotto-Ziehung nach, die nur auf die Uhr wartet (siehe
        # _lotto_nachholen) - hoechstens einer gleichzeitig.
        self._lotto_nachholer = None
        # Die gesicherte Warteschlange wird nur nach dem START zurueckgeholt,
        # nicht nach jedem Reconnect (on_ready feuert dann erneut).
        self._musik_wiederhergestellt = False
        # Welche Laune der Status gerade zeigt (siehe _launen_status) - aendert
        # sie sich, wechselt der Status sofort statt erst nach einer Minute.
        self._laune_im_status = ""
        # Der EINE Herunterfahr-Task (siehe close) - jeder weitere Aufruf wartet
        # auf ihn, statt ein zweites Mal zu sichern und abzumelden.
        self._schliessen = None
        # Das Soundboard lag frueher global in voicegags.json - einmal
        # uebernehmen, sobald die Server bekannt sind.
        self._soundboard_uebernommen = False
        # Damit die "Guild nicht auffindbar"-Warnung der Aktie nicht jede Minute
        # ins Log rauscht.
        self._floaktie_guild_warned = False
        # Laufende Hintergrund-Tasks festhalten, damit der Garbage Collector sie nicht
        # vorzeitig einsammelt (asyncio.create_task gibt nur eine schwache Referenz).
        self._bg_tasks = set()
        # Sammel-Loeschung: Ein Timer + einzelner DELETE-Call PRO Nachricht hat bei
        # Chat-Bursts das Rate-Limit gerissen (60 s spaeter feuerten Dutzende DELETEs
        # gleichzeitig -> 429). Stattdessen sammeln wir faellige Nachrichten je Channel
        # und loeschen sie gebuendelt (Bulk-Delete: bis 100 Nachrichten = 1 API-Call).
        self._pending_deletes = {}
        # IDs, deren Loeschung autodelete_batch_loop gerade abschickt - schon
        # aus _pending_deletes heraus, aber noch nicht weg (siehe _sweepable).
        self._loescht_gerade = set()
        # Rechtsklick-Befehle (Nachricht/Person -> Apps). Der Baum haengt sich
        # selbst an den Client; angemeldet wird in setup_hook.
        self.tree = app_commands.CommandTree(self)
        self._rechtsklick_zuletzt = {}   # uid -> monotonic ('nie' = -inf)
        self._bann_wache_gemeldet = set()  # uids, deren Fehler schon im Log steht

    async def setup_hook(self):
        """Laeuft genau EINMAL pro Prozess, nach dem Login und vor der
        Gateway-Verbindung - anders als on_ready, das bei jedem Reconnect
        wieder feuert.

        Hier melden sich die Knoepfe an, die einen Neustart ueberleben: ein
        DynamicItem erkennt man an seiner custom_id, egal welche Nachricht es
        traegt. Vorher waren die Panels von Lotto, Aktie und Haendler nach jedem
        Neustart tot ("Diese Interaktion ist fehlgeschlagen").

        Giveaway- und Wordle-Knopf stehen auch hier: sie waren normale Knoepfe
        in Views ohne Timeout, und discord.py hielt jede davon fuer immer fest."""
        for modul in DYNAMISCHE_MODULE:
            knoepfe = getattr(modul, "DYNAMISCHE_KNOEPFE", ()) or ()
            if knoepfe:
                self.add_dynamic_items(*knoepfe)
                log.info("Dauerhafte Knoepfe angemeldet: %s (%d).",
                         modul.__name__, len(knoepfe))
        self.add_dynamic_items(HilfeAuswahl)
        self._spawn(self._hilfe_vorrendern())
        self._rechtsklick_anmelden()
        # SIGTERM (systemctl stop/restart, docker stop) und SIGINT (Strg+C):
        # erst sichern, dann sauber abmelden. Vorher beendete SIGTERM Python
        # sofort - bis zu 60 s Wortzaehler, 3 s Schulden/Handel und das
        # Gedaechtnis waren weg. Und in Docker ist Python PID 1: dort ignoriert
        # der Kernel ein SIGTERM ohne Handler ganz, docker stop wartete 10 s
        # und schoss dann mit SIGKILL.
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, lambda s=sig: self._spawn(self._sauber_beenden(s)))
            except (NotImplementedError, RuntimeError, ValueError):
                pass        # Windows / nicht im Hauptthread - dann ohne

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        task.add_done_callback(_task_fehler_melden)
        return task

    async def _reply_chunks(self, message, text):
        """Schickt eine (ggf. lange) Antwort: erstes Stueck als Antwort, Rest normal.

        Das erste Stueck geht ueber basis.antworte - das kommt auch an, wenn die
        Frage inzwischen geloescht ist (Aufraeum-Kanal, Nutzer, Mod)."""
        for i, teil in enumerate(_split_message(text)):
            if i == 0:
                if await basis.antworte(message, teil) is None:
                    break
                continue
            try:
                await message.channel.send(teil)
            except discord.HTTPException as exc:
                log.error("Antwort konnte nicht gesendet werden: %s", exc)
                break

    async def _send_reply(
        self, message, payload
    ):
        """Sendet eine Antwort - Bilder (File) als Anhang, Menues (Embed) als Embed,
        normale Antworten als Text."""
        if isinstance(payload, discord.File):
            await basis.antworte(message, file=payload)
            return
        if isinstance(payload, discord.Embed):
            await basis.antworte(message, embed=payload)
            return
        if not isinstance(payload, str):
            # Auffangnetz: hier landet nur, was weder File noch Embed noch Text
            # ist - praktisch also ein durchgerutschtes HANDLED. Lieber eine
            # klare Zeile im Log als ein AttributeError im Antwort-Weg.
            log.error("Unbekannte Antwort-Art %s - nicht gesendet. Fehlt das "
                      "Modul in _HANDLED_SENTINELS?", type(payload).__name__)
            return
        await self._reply_chunks(message, payload)

    async def restart_soon(self, verzoegerung=2.0):
        """Neustart mit kurzer Verzoegerung - fuer Aufrufer ausserhalb (Web-Panel),
        damit deren HTTP-Antwort noch rausgeht, bevor der Prozess weg ist."""
        try:
            await asyncio.sleep(max(0.0, float(verzoegerung)))
        except Exception:  # noqa: BLE001
            pass
        await self._restart_bot()

    async def _alles_sichern(self, vor_abmelden=False):
        """Alles, was noch im Speicher wartet, auf die Platte - vor Neustart UND
        vor dem Beenden (SIGTERM).

        vor_abmelden=True nur im ERSTEN Durchgang von _herunterfahren: dann
        auch die laufende Warteschlange und offene Playlist-Assistenten. Beim
        Nachsichern hat das Abmelden die Voice-Verbindungen schon getrennt -
        ein zweiter Schnappschuss saehe nur noch die halb abgebaute Musik (der
        Song, der lief, ist dann weg), und ein zweites Speichern haengte die
        Songs eines Assistenten doppelt an.

        Schulden, Handel und Profil fuehren eigene "geaendert"-Merker und hingen
        NICHT an store.alle_sichern. Wurde innerhalb ihrer 3 s Sammelzeit neu
        gestartet, stand die Umbuchung schon in economy.json, der Posten in
        schulden.json aber noch nicht - der Schuldner zahlte dann doppelt.
        Deshalb hier ausdruecklich und bedingungslos: einmal zu viel schreiben
        kostet Millisekunden, einmal zu wenig kostet Coins."""
        schritte = []
        if WORDS_ENABLED:
            schritte.append(("Wort-Zaehler", words.flush_now))
        if GEHIRN_ENABLED:
            schritte.append(("Gedaechtnis", gehirn.flush_now))
        if MUSIC_ENABLED:
            schritte.append(("Musik-Verlauf", music.verlauf_speichern))
        if PROFIL_ENABLED:
            schritte.append(("Namensverlauf", profil.flush))
        for name, modul in (("Schulden", schulden), ("Handel", handel)):
            inst = getattr(modul, "instance", None)
            if inst is None or getattr(inst, "_store", None) is None:
                continue
            speichern = getattr(inst, "_save", None) or inst._store.save
            schritte.append((name, speichern))
        # Die laufende Warteschlange (Position, Pause, Radio) - sie soll den
        # Neustart ueberleben. sichern() merkt sich dabei, dass Flo herunter-
        # faehrt: das Trennen vom Voice beim Abmelden aendert und loescht den
        # Stand dann nicht mehr (merken/vergessen sind danach No-ops).
        if vor_abmelden and MUSIKZUSTAND_ENABLED:
            schritte.append(("Musik-Zustand", musikzustand.sichern))
        # Playlist-Assistenten mit Songs, die noch keiner mit 'fertig'
        # abgeschlossen hat - sonst waeren die eingefuegten Songs weg.
        if vor_abmelden and PLAYLISTS_ENABLED:
            schritte.append(("Playlist-Assistenten", playlists.offene_sichern))
        # Voice-Clips: Puffer leer, laufende Schnitte abbrechen, Temp-Ordner weg -
        # nichts vom Ton ueberlebt das Herunterfahren.
        if vor_abmelden and CLIPS_ENABLED:
            schritte.append(("Clips", clips.herunterfahren))
        # Und zum Schluss ALLES, was noch im Sammler haengt - economy und jeder
        # kuenftige Store, ohne dass hier eine Zeile dazukommen muss.
        schritte.append(("Speicher", store.alle_sichern))
        for name, schritt in schritte:
            try:
                await schritt()
            except Exception:  # noqa: BLE001 - einer darf die anderen nie aufhalten
                log.exception("%s: Sichern vor dem Beenden fehlgeschlagen", name)

    async def close(self):
        """Faehrt Flo GANZ herunter. Jeder Weg nach draussen landet hier:
        SIGTERM/SIGINT, 'flo restart', --check/--once und das Ende von run().

        Vorher schloss close() nur die Discord-Verbindung. Die geteilte
        aiohttp-Session, der Verbindungspool des LLM-Clients und das Web-Panel
        blieben offen ("Unclosed client session" bei JEDEM Beenden), und was
        nach dem letzten Sichern noch gebucht wurde, hing nur in save_soon und
        starb mit dem Loop.

        Mehrfache Aufrufe (Signal und danach das Ende von run()) laufen nur
        einmal - jeder weitere wartet auf den ersten."""
        if self._schliessen is None:
            self._schliessen = asyncio.create_task(self._herunterfahren())
        # shield: bricht jemand SEIN Warten ab (etwa einen abgebrochenen
        # Neustart-Task), laeuft das Herunterfahren fuer alle anderen weiter.
        await asyncio.shield(self._schliessen)

    async def __aexit__(self, *_fehler):
        # discord.py wartet hier nur auf SEINEN Schliess-Task, und der ist
        # fertig, sobald die Verbindung zu ist. Das Nachsichern und das
        # Schliessen der KI-Verbindungen danach liefen dann noch, waehrend
        # asyncio.run schon alle Tasks abbricht. close() ist gegen Doppelaufrufe
        # geschuetzt - hier also einfach auf das GANZE Herunterfahren warten.
        await self.close()

    #: So lange darf das Web-Panel beim Beenden hoechstens brauchen (Sekunden).
    #: Haengt es, bleibt Flo sonst angemeldet und nimmt Nachrichten an, ein
    #: Neustart wartet, und docker stop schiesst vor dem Abmelden.
    PANEL_FRIST = 5.0

    async def _herunterfahren(self):
        """Die Reihenfolge ist Absicht:
        1. sichern - solange noch alles lebt (haengt das Abmelden, ist das
           Wichtige trotzdem auf der Platte; docker stop wartet nur 10 s);
           NUR hier auch Warteschlange und Playlist-Assistenten,
        2. Web-Panel zu - von dort kommen keine neuen Buchungen mehr,
        3. Discord ab - Voice, Gateway, HTTP,
        4. nachsichern - was beim Abmelden noch gebucht wurde (Voice-Ende,
           eine letzte Tilgung): ALLES, nicht nur economy - Schulden & Co.
           haengen sonst in einem Sammel-Task, den asyncio.run abbricht,
        5. KI-Verbindungen zu - erst jetzt, damit eine Nachricht aus den
           letzten Millisekunden nicht an einem geschlossenen Client scheitert.
        Gesichert wird nur im Dauerbetrieb: --check/--once laufen womoeglich
        NEBEN dem Dienst und duerften dessen Dateien nie ueberschreiben."""
        if MODE == "loop":
            try:
                await self._alles_sichern(vor_abmelden=True)
            except Exception:  # noqa: BLE001 - einer darf die anderen nie aufhalten
                log.exception("Sichern beim Beenden fehlgeschlagen")
        try:
            await asyncio.wait_for(webpanel.stop(), self.PANEL_FRIST)
        except asyncio.TimeoutError:
            log.warning("Web-Panel hielt nach %.0f s noch nicht an - beende trotzdem.",
                        self.PANEL_FRIST)
        except Exception:  # noqa: BLE001
            log.exception("Web-Panel liess sich beim Beenden nicht anhalten")
        try:
            await super().close()
        except Exception:  # noqa: BLE001
            log.exception("Abmelden bei Discord fehlgeschlagen")
        if MODE == "loop":
            try:
                await self._alles_sichern()
            except Exception:  # noqa: BLE001
                log.exception("Nachsichern beim Beenden fehlgeschlagen")
        try:
            await ai.aclose()
        except Exception:  # noqa: BLE001
            log.exception("KI: Verbindungen liessen sich beim Beenden nicht schliessen")

    async def _sauber_beenden(self, sig=None):
        """SIGTERM/SIGINT: sichern, abmelden, fertig - das Sichern steckt in
        close(). Zweimal hintereinander (ungeduldiges Strg+C) laeuft es nur
        einmal."""
        if getattr(self, "_beendet_schon", False):
            return
        self._beendet_schon = True
        log.warning("Signal %s - sichere alles und melde mich ab.",
                    getattr(sig, "name", sig) or "?")
        try:
            await self.close()
        except Exception:  # noqa: BLE001
            log.exception("Abmelden beim Beenden fehlgeschlagen")

    async def _restart_bot(self):
        """Startet den GANZEN Prozess neu (re-exec) - funktioniert lokal und unter
        systemd, unabhaengig von einem Supervisor. Vorher sichern und Voice/
        Gateway sauber schliessen (beides macht close()), damit nichts verloren
        geht und ffmpeg-Subprozesse nicht verwaisen."""
        await asyncio.sleep(0.4)  # der Interaktions-Antwort Zeit zum Rausgehen geben
        try:
            await self.close()
        except Exception:  # noqa: BLE001 - egal, wir starten gleich eh neu
            log.exception("Schliessen vor dem Neustart fehlgeschlagen")
        argv = list(getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv])
        log.warning("Neustart per Re-exec: %s", " ".join(argv))
        try:
            os.execv(argv[0], argv)
        except OSError:
            # Fallback: sauber beenden (systemd 'Restart=' bringt ihn wieder hoch).
            log.exception("Re-exec fehlgeschlagen - beende stattdessen mit Code 42.")
            os._exit(42)

    def _help_categories(self):
        """Liefert (key, emoji, label) je AKTIVEM Bereich - Reihenfolge = Button-Reihenfolge."""
        cats = [
            ("musik", "🎵", "Musik", MUSIC_ENABLED),
            # Die Seite, sobald die Musik laeuft: Radio und die Abstimmung beim
            # Skip gehoeren zur Musik selbst. Welche Zeilen sonst noch darauf
            # stehen (Playlists, Wrapped), entscheidet _hilfe_eintraege.
            ("playlist", "🎶", "Playlists & Radio", MUSIC_ENABLED),
            ("spiele", "🎮", "Spiele", GAMES_ENABLED),
            ("economy", "📈", "Level & Coins", ECONOMY_ENABLED),
            ("casino", "🎰", "Casino", CASINO_ENABLED),
            ("wörter", "📊", "Wörter", WORDS_ENABLED),
            ("terraria", "🌳", "Terraria", TERRARIA_ENABLED),
            ("chaos", "😈", "Chaos", FUN_ENABLED),
            ("bilder", "🎨", "Bilder", MEDIA_ENABLED),
            ("voice", "🔊", "Voice", VOICE_GAGS_ENABLED or CLIPS_ENABLED),
            ("mod", "🛡️", "Moderation", MOD_ENABLED),
            ("ki", "💬", "KI", AI_ENABLED),
            ("leben", "🎂", "Server-Leben", LAUNEN_ENABLED or NACHHAKEN_ENABLED
             or ZITATE_ENABLED or GEBURTSTAGE_ENABLED),
            ("arbeit", "🧰", "Arbeit", ARBEIT_ENABLED),
            ("profil", "🔎", "Profil", PROFIL_ENABLED),
            ("einstellungen", "⚙️", "Einstellungen", True),
        ]
        return [(k, e, l) for k, e, l, on in cats if on]

    async def _help_file(self, key):
        """Hilfe-Karte als Bild (einmal gerendert, dann aus dem Cache).

        Der Cache haengt auch am Namen: die Uebersicht traegt ihn im Titel, und
        vorher bekam jeder Server die Karte mit dem Namen des ersten."""
        png = self._help_png_cache.get((key, ai.bot_name()))
        if png is None:
            try:
                if key == "_overview":
                    entries = [(label, _hilfe_hinweis(k), _rgb(_HELP_DATA[k][1]))
                               for k, _e, label in self._help_categories() if k in _HELP_DATA]
                    buf = await asyncio.to_thread(
                        render.help_card, f"{ai.bot_name().upper()} – HILFE",
                        (88, 101, 242), entries, subtitle="Kategorie unten antippen")
                else:
                    titel, farbe, _alle = _HELP_DATA[key]
                    buf = await asyncio.to_thread(render.help_card, titel,
                                                  _rgb(farbe), _hilfe_eintraege(key))
                png = buf.getvalue()
                self._help_png_cache[(key, ai.bot_name())] = png
            except Exception:  # noqa: BLE001 - dann eben Text-Fallback
                log.exception("Hilfe-Karte fehlgeschlagen (%s)", key)
                return None
        fname = "help_uebersicht.png" if key == "_overview" else f"help_{key}.png"
        return discord.File(io.BytesIO(png), filename=fname)

    async def _hilfe_nachricht(self, key):
        """(HelpView, Karte) fuer die Uebersicht (key=None) oder eine Kategorie."""
        key = key if key in _HELP_DATA else None
        datei = await self._help_file(key or "_overview")
        return HelpView(key, bild=datei.filename if datei else None), datei

    async def _hilfe_senden(self, message, key=None):
        """Hilfe als Antwort auf eine Nachricht (Server und Besitzer-DM)."""
        view, datei = await self._hilfe_nachricht(key)
        kw = {"view": view}
        if datei is not None:
            kw["file"] = datei
        await basis.antworte(message, None, **kw)

    async def _hilfe_zeigen(self, interaction, key):
        """Auswahl im Hilfe-Menue -> die Seite nur fuer den, der geklickt hat.

        In der oeffentlichen Nachricht kommt eine private Seite dazu; wer in
        seiner privaten Seite weiterblaettert, blaettert DORT (kein Stapel)."""
        key = key if key in _HELP_DATA else None   # '_uebersicht' & Unbekanntes
        with ai.guild_kontext(interaction.guild_id or 0):
            if (key or "_overview", ai.bot_name()) not in self._help_png_cache:
                # Erste Karte rendert ein paar hundert ms - Discord gibt drei
                # Sekunden. Sicher ist sicher.
                await interaction.response.defer(ephemeral=True, thinking=False)
            view, datei = await self._hilfe_nachricht(key)
        dateien = [datei] if datei is not None else []
        privat = interaction.message is not None and interaction.message.flags.ephemeral
        if interaction.response.is_done():
            if privat:
                await interaction.edit_original_response(view=view, attachments=dateien)
            else:
                await interaction.followup.send(view=view, files=dateien, ephemeral=True)
        elif privat:
            await interaction.response.edit_message(view=view, attachments=dateien)
        else:
            await interaction.response.send_message(view=view, files=dateien, ephemeral=True)

    async def _hilfe_vorrendern(self):
        """Alle Hilfe-Karten einmal beim Start rendern - sonst wartet der
        Erste, der eine Kategorie waehlt, auf Pillow."""
        for key in ["_overview", *(k for k, _e, _l in self._help_categories()
                                   if k in _HELP_DATA)]:
            await self._help_file(key)

    def icon_guilds(self):
        """Alle Server, die ihr Icon von Flo setzen lassen wollen.

        Ein frisch eingeladener Server bekommt sein Icon NICHT ungefragt
        getauscht - das muss dort erst eingeschaltet werden (guildcfg
        'icon_auto', von Haus aus nur auf dem Hauptserver an)."""
        return [g for g in self.guilds if guildcfg.an(g.id, "icon_auto")]

    async def update_icon(self, *, force = False):
        """Setzt das Server-Icon auf jedem Server, der das eingeschaltet hat.
        Rueckgabe: Anzahl der Server, bei denen wirklich etwas geaendert wurde."""
        now = datetime.now(TIMEZONE)
        filename = schedule_logic.get_image_filename(now)

        ziele = self.icon_guilds()
        if not ziele:
            return 0
        # Datei nur EINMAL lesen, egal wie viele Server sie bekommen.
        faellig = [g for g in ziele
                   if force or self._current_filename.get(g.id) != filename]
        if not faellig:
            return 0

        path = IMAGE_DIR / filename
        if not path.exists():
            log.error("Bilddatei fehlt: %s", path)
            return 0
        try:
            data = path.read_bytes()
        except OSError as exc:
            log.error("Bilddatei nicht lesbar: %s", exc)
            return 0

        geaendert = 0
        for guild in faellig:
            if not guild.me.guild_permissions.manage_guild:
                log.error("%s: Flo fehlt 'Server verwalten' - Icon bleibt.", guild.name)
                continue
            try:
                await guild.edit(
                    icon=data,
                    reason="Automatische Tageszeit-/Jahreszeit-Anpassung",
                )
            except (discord.HTTPException, OSError) as exc:
                log.error("%s: Icon-Aenderung fehlgeschlagen: %s", guild.name, exc)
                continue
            self._current_filename[guild.id] = filename
            geaendert += 1
            log.info(
                "Server-Icon gesetzt: %s auf %s  (%s)",
                filename, guild.name, now.strftime("%Y-%m-%d %H:%M %Z"),
            )
        return geaendert

    async def run_check(self):
        """Diagnose: Login, Server, Rechte und Bilder pruefen - ohne Aenderung."""
        now = datetime.now(TIMEZONE)
        target = schedule_logic.get_image_filename(now)
        log.info("Lokale Zeit: %s", now.strftime("%Y-%m-%d %H:%M %Z"))
        log.info("Aktuell faelliges Bild: %s", target)

        if not self.guilds:
            log.error("Flo ist auf KEINEM Server. Einladen mit: %s", invite_url())
            return

        log.info("Flo ist auf %d Server(n):", len(self.guilds))
        for guild in self.guilds:
            zuhause = " [Hauptserver]" if GUILD_ID and guild.id == GUILD_ID else ""
            eigene = len(guildcfg.alle(guild.id))
            icon = "an" if guildcfg.an(guild.id, "icon_auto") else "aus"
            log.info(
                "   %s (ID %s, %s Mitglieder)%s - Icon-Automatik %s, "
                "'Server verwalten': %s, %d Einstellungen",
                guild.name, guild.id, guild.member_count, zuhause, icon,
                "JA" if guild.me.guild_permissions.manage_guild else "NEIN",
                eigene,
            )
        if GUILD_ID and self.get_guild(GUILD_ID) is None:
            log.error("Der Hauptserver %s ist NICHT dabei - GUILD_ID falsch gesetzt?",
                      GUILD_ID)

        log.info("Bilder im Ordner %s:", IMAGE_DIR)
        for fn in schedule_logic.all_image_filenames():
            exists = (IMAGE_DIR / fn).exists()
            log.info("   [%s] %s", "vorhanden" if exists else "  FEHLT  ", fn)

    @tasks.loop(seconds=BANN_WACHE_SEKUNDEN)
    async def bann_wache_loop(self):
        """Haelt die Leute aus BANN_WACHE_LEUTE auf BANN_WACHE_SERVER gebannt."""
        try:
            await self._bann_wache()
        except Exception:
            log.exception("Bann-Wache fehlgeschlagen - laeuft weiter")

    async def _bann_wache(self):
        guild = self.get_guild(BANN_WACHE_SERVER)
        if guild is None:
            return
        for uid in BANN_WACHE_LEUTE:
            ziel = discord.Object(id=uid)
            try:
                await guild.fetch_ban(ziel)
                continue                        # schon gebannt
            except discord.NotFound:
                pass                            # nicht gebannt -> bannen
            except discord.HTTPException as exc:
                if uid not in self._bann_wache_gemeldet:
                    self._bann_wache_gemeldet.add(uid)
                    log.error("Bann-Wache: Bann von %s nicht pruefbar (%s) - "
                              "fehlt Flo das Recht 'Mitglieder bannen'?", uid,
                              getattr(exc, "status", "?"))
                continue
            try:
                await guild.ban(ziel, reason="Flo Bann-Wache: dauerhaft gesperrt",
                                delete_message_seconds=0)
                self._bann_wache_gemeldet.discard(uid)
                log.warning("Bann-Wache: %s war nicht gebannt - jetzt gebannt.", uid)
            except discord.HTTPException as exc:
                if uid not in self._bann_wache_gemeldet:
                    self._bann_wache_gemeldet.add(uid)
                    log.error("Bann-Wache: %s liess sich nicht bannen (%s) - Recht "
                              "'Mitglieder bannen' und Rollen-Reihenfolge pruefen.", uid,
                              getattr(exc, "status", "?"))

    @tasks.loop(seconds=CHECK_INTERVAL_SECONDS)
    async def icon_loop(self):
        # Prueft regelmaessig (Standard: jede Minute), ob ein anderes Bild faellig
        # ist. Discord wird nur angesprochen, wenn sich das Bild wirklich aendert.
        # try/except, damit eine einzelne Fehlrunde die Schleife NICHT stoppt.
        try:
            await self.update_icon()
        except Exception:
            log.exception("Fehler im Icon-Check - Loop laeuft weiter")

    @tasks.loop(seconds=STATUS_INTERVAL_SECONDS)
    async def status_loop(self):
        """Wechselt den Status-Text (Bot bleibt 'idle') - hoechstens alle
        STATUS_WECHSEL_SEKUNDEN - und schreibt den Namensverlauf weg."""
        jetzt = time.monotonic()
        # Einmal je Takt auf die Uhr schauen: uhr.stabil() merkt einen Sprung
        # nur, wenn jemand fragt. Dieser Loop laeuft immer (auch ohne ein
        # einziges Modul aus dem Server-Leben) - so steht der Sprung beim
        # Booten nach Sekunden im Log, nicht erst beim naechsten Monatswechsel,
        # und die Gnade danach zaehlt ab dem Sprung.
        uhr.stabil()
        # Hat Flo eine neue Laune, zeigt der Status sie im naechsten Takt -
        # nicht erst, wenn der Spruch sowieso dran waere.
        if LAUNEN_ENABLED and self._laune_gewechselt():
            self._status_gewechselt = float("-inf")
        # Ohne Gateway gibt es niemanden, dem man den Status sagen koennte:
        # change_presence schreibt in den sterbenden Websocket ("Cannot write
        # to closing transport", 45x in einer Minute Netz-Wackler). Sobald die
        # Verbindung zurueck ist, setzt _gateway_zurueck den Status gleich neu.
        if (jetzt - self._status_gewechselt >= STATUS_WECHSEL_SEKUNDEN
                and self.gateway_stabil(gnade=0)):
            self._status_gewechselt = jetzt
            weisheit = WEISHEITEN[self._weisheit_index % len(WEISHEITEN)]
            self._weisheit_index += 1
            if LAUNEN_ENABLED:
                weisheit = self._launen_status(weisheit)
            try:
                await self.change_presence(
                    status=discord.Status.idle,
                    activity=discord.CustomActivity(name=weisheit),
                )
                log.debug("Status (idle): %s", weisheit)
            except Exception as exc:  # noqa: BLE001 - ein Spruch ist nie wichtig
                # Fast immer ein Abriss, den on_disconnect gleich meldet - der
                # naechste Wechsel kommt sowieso.
                log.debug("Status-Update fehlgeschlagen: %s", exc)
        _herzschlag(self)
        # Gesammelte Namensaenderungen wegschreiben. BEWUSST hier und nicht im
        # Voice-Takt: der startet nur mit eingeschalteter Wirtschaft, und dann
        # waere der Namensverlauf ohne economy nie auf der Platte gelandet.
        # Dieser Loop laeuft immer. Kostet nichts, wenn sich nichts geaendert hat.
        if PROFIL_ENABLED:
            try:
                await profil.flush()
            except Exception:
                log.exception("Namensverlauf-Speichern fehlgeschlagen")

    # --- Flos Laune im Status -------------------------------------------------
    def _heim_gid(self):
        """Wessen Laune der Status zeigt: die des Hauptservers, ohne GUILD_ID
        die des ersten. Der Status gilt fuer Flo als Ganzes, nicht je Server."""
        if GUILD_ID:
            return GUILD_ID
        return self.guilds[0].id if self.guilds else 0

    def _heim_laune(self):
        """(gid, an, Laune als kurzes Wort) des Heim-Servers - "" = keine."""
        gid = self._heim_gid()
        if not gid or not features.is_on_in(gid, "launen"):
            return gid, False, ""
        return gid, True, laune.stand(gid) or ""

    def _laune_gewechselt(self):
        """Ist die Laune eine andere als die, die der Status gerade zeigt?"""
        try:
            _gid, _an, stand = self._heim_laune()
        except Exception:  # noqa: BLE001 - ein Spruch ist nie wichtig
            log.debug("Launen-Stand nicht lesbar", exc_info=True)
            return False
        return stand != self._laune_im_status

    def _launen_status(self, weisheit):
        """Der Spruch fuer den Status - von Flos Laune, wenn sie etwas zu sagen
        hat, sonst der normale. Hoechstens 128 Zeichen (Discords Grenze)."""
        try:
            gid, an, self._laune_im_status = self._heim_laune()
            zeile = laune.status_zeile(gid, weisheit) if an else None
        except Exception:  # noqa: BLE001
            log.exception("Launen-Status fehlgeschlagen - nehme den normalen Spruch")
            return weisheit
        return (zeile or weisheit)[:128]

    @tasks.loop(seconds=economy.VOICE_TICK_SECONDS)
    async def voice_xp_loop(self):
        """Gibt regelmaessig XP an aktive Mitglieder in Sprachkanaelen (Voice-Zeit).
        Laeuft ueber ALLE Server - Level und Coins sind fuer alle dieselben."""
        for guild in self.guilds:
            if not features.is_on_in(guild.id, "economy"):
                continue
            try:
                await economy.tick_voice(guild)
            except Exception:
                log.exception("Voice-XP-Loop Fehler (%s) - laeuft weiter", guild.name)
        # FloCorp-Aktionaere kassieren im gleichen Takt ihre Voice-Dividende. In
        # EINEM Aufruf ueber alle Server: wer auf zweien im Call sitzt, soll die
        # Dividende trotzdem nur einmal bekommen.
        if FLOAKTIE_ENABLED and features.is_on("floaktie"):
            try:
                await floaktie.pay_voice_dividends(self.aktien_guilds())
            except Exception:
                log.exception("FloCorp-Dividenden-Zahlung fehlgeschlagen - laeuft weiter")

    @tasks.loop(seconds=music.VOICE_HEAL_SECONDS)
    async def voice_heal_loop(self):
        """Voice-Watchdog: haelt den Musik-Bot in seinem Sprachkanal und repariert
        Desyncs/Zombie-Verbindungen selbst (siehe music.heal_voice). Jeder Server
        hat seinen eigenen Player, also auch seinen eigenen Watchdog."""
        for guild in self.guilds:
            try:
                await music.heal_voice(guild)
            except Exception:
                log.exception("Voice-Heal-Loop Fehler (%s) - laeuft weiter", guild.name)
        # Im selben Takt: Playlist-Assistenten (Frist, Status-Nachricht) und
        # der Schnappschuss der Warteschlangen. Getrennte try-Bloecke - der
        # eine darf den anderen nie mitnehmen.
        if PLAYLISTS_ENABLED:
            try:
                await playlists.tick(self)
            except Exception:
                log.exception("Playlist-Takt fehlgeschlagen - laeuft weiter")
        if MUSIKZUSTAND_ENABLED:
            try:
                await musikzustand.takt()
            except Exception:
                log.exception("Musik-Zustand-Takt fehlgeschlagen - laeuft weiter")
        # Voice-Clips: abgleichen (Sendepause, Funktion aus), Puffer stutzen,
        # wach halten, 5-Minuten-Bericht. Eigener try - wie alles hier.
        if CLIPS_ENABLED:
            try:
                await clips.tick(self)
            except Exception:
                log.exception("Clips-Takt fehlgeschlagen - laeuft weiter")

    @tasks.loop(seconds=ALLTAG_TAKT)
    async def alltag_loop(self):
        """Der Takt fuer das Server-Leben: Launen, Nachhaken, Zitat der Woche,
        Geburtstage, Musik-Wrapped.

        Was faellig ist, entscheidet jedes Modul selbst - und auf welchen
        Servern es an ist (features.is_on_in). Wer nach der Wanduhr plant,
        fragt uhr.stabil() und merkt sich, was er erledigt hat, als Schluessel,
        der nur vorwaerts laeuft: so feuert nach einem Uhrsprung nichts doppelt,
        und das Nachhol-Fenster sorgt dafuer, dass kein Tag ausfaellt.

        Jedes Modul bekommt hoechstens ALLTAG_FRIST - wer haengt (Netz, KI
        ohne eigene Frist), wird abgebrochen, statt alle anderen aufzuhalten.
        Die Sendepause prueft der Takt NICHT: was ein Modul von sich aus
        postet, fragt admin.is_locked() selbst (und holt danach nach)."""
        # Bei jedem Takt einmal auf die Uhr schauen - so faellt ein Sprung auch
        # dann auf, wenn gerade kein Modul nach ihr fragt.
        uhr.stabil()
        if not self.gateway_stabil():
            # Gerade neu verbunden oder weg: Server und Kanaele sind noch nicht
            # wieder einsortiert. Die naechste Runde holt es nach.
            return
        for name, geladen, modul in (
            ("Launen", LAUNEN_ENABLED, laune),
            ("Nachhaken", NACHHAKEN_ENABLED, nachhaken),
            ("Zitate", ZITATE_ENABLED, zitate),
            ("Geburtstage", GEBURTSTAGE_ENABLED, geburtstage),
            ("Musik-Wrapped", MUSIKSTATS_ENABLED, musikstats),
        ):
            if not geladen:
                continue
            try:
                await asyncio.wait_for(modul.tick(self), ALLTAG_FRIST)
            except asyncio.TimeoutError:
                log.error("%s-Takt hing laenger als %.0f s - abgebrochen, die "
                          "naechste Runde versucht es neu.", name, ALLTAG_FRIST)
            except Exception:
                log.exception("%s-Takt fehlgeschlagen - laeuft weiter", name)

    @tasks.loop(seconds=EVENT_INTERVAL_SECONDS)
    async def event_loop(self):
        """Zieht im Takt mit kleiner Wahrscheinlichkeit ein Zufalls-Event (Schnell-tippen)."""
        for guild in self.guilds:
            if not features.is_on_in(guild.id, "games"):
                continue
            try:
                await games.maybe_event(guild)
            except Exception:
                log.exception("Event-Loop Fehler (%s) - laeuft weiter", guild.name)

    def _event_channel(self, guild):
        """Ziel-Channel fuer oeffentliche Ansagen (Haendler, Lotto, ...) auf DIESEM
        Server: der eingestellte Ansagen-Kanal, sonst der System-Channel. None,
        wenn dort nirgends gesendet werden darf."""
        if guild is None:
            return None
        cid = guildcfg.get(guild.id, "ansage_channel")
        channel = guild.get_channel(cid) if cid else None
        if channel is None or not channel.permissions_for(guild.me).send_messages:
            channel = guild.system_channel
        if channel is None or not channel.permissions_for(guild.me).send_messages:
            return None
        return channel

    def _ansage_channels(self, feature=None):
        """Je Server der Kanal fuer oeffentliche Ansagen - fuer alles, was die
        ganze Wirtschaft betrifft (Haendler, Lotto, Shop). Coins und Titel sind
        fuer alle Server dieselben, also erfaehrt es auch jeder Server.
        Server, die das Feature abgeschaltet haben, bleiben aussen vor."""
        raus = []
        for guild in self.guilds:
            if feature and not features.is_on_in(guild.id, feature):
                continue
            channel = self._event_channel(guild)
            if channel is not None:
                raus.append(channel)
        return raus

    def aktien_guilds(self):
        """Alle Server, deren Calls und Chat den $FLO-Kurs bewegen duerfen.

        Es gibt genau EINE Aktie. Ein neu dazugekommener Server soll den Kurs
        nicht ungefragt mitbewegen - das schaltet man dort erst ein (guildcfg
        'aktie_zaehlt', von Haus aus nur auf dem Hauptserver an)."""
        return [g for g in self.guilds
                if guildcfg.an(g.id, "aktie_zaehlt")
                and features.is_on_in(g.id, "floaktie")]

    @tasks.loop(seconds=MERCHANT_TICK_SECONDS)
    async def merchant_loop(self):
        """Prueft, ob der fahrende Haendler gerade ankommt oder weiterzieht, und
        postet die Ansage (mit Kauf-/Tausch-Panel beim Eintreffen) auf jedem
        Server. Jeder Server bekommt ein EIGENES Panel - eine View gehoert zu
        genau einer Nachricht."""
        try:
            res = await merchant.tick()
        except Exception:
            log.exception("Haendler-Loop Fehler - laeuft weiter")
            return
        if res is None:
            return
        for channel in self._ansage_channels("merchant"):
            try:
                if res.kind == "arrive":
                    view = merchant.build_view()
                    msg = await channel.send(embed=res.embed, view=view)
                    view.message = msg
                    # Ueber merchant schuetzen, nicht direkt: dort wird das
                    # vorige Panel dieses Kanals wieder abgemeldet. Sonst
                    # sammelt der Schutz mit jeder Haendler-Ankunft eine ID
                    # mehr, die nie wieder herauskommt.
                    merchant.protect_panel(msg, slot=f"ansage:{channel.id}")
                else:
                    await channel.send(embed=res.embed)
            except Exception:
                # BEWUSST breit: hier lief frueher nur 'except HTTPException',
                # und ein AttributeError (fehlender merchant-Alias) hat den
                # ganzen tasks.loop DAUERHAFT gestoppt - die Ankunft wurde nie
                # angesagt, auch nach einem Neustart nicht mehr.
                log.exception("Haendler-Ansage konnte in #%s nicht gesendet werden",
                              getattr(channel, "name", "?"))

    @tasks.loop(seconds=GEHIRN_TICK_SECONDS)
    async def gehirn_loop(self):
        """Macht aus dem Mitgehoerten dauerhaftes Wissen ueber Leute und Server.

        Laeuft NUR ueber die Server, auf denen das Feature an ist - ein Server,
        der nicht will, dass Flo sich Dinge merkt, soll auch nicht heimlich in
        einen Puffer wandern."""
        try:
            await gehirn.tick(
                [g for g in self.guilds if features.is_on_in(g.id, "gehirn")])
        except Exception:
            log.exception("Gedaechtnis-Loop Fehler - laeuft weiter")

    @tasks.loop(seconds=ARBEIT_TICK_SECONDS)
    async def arbeit_loop(self):
        """Legt das Wort des Tages raus, sobald auf einem Server genug Leute im
        Voice sitzen - hoechstens einmal pro Tag und Server.

        Die Uhr entscheidet hier bewusst NICHT: ein Raetsel um 4 Uhr morgens in
        einen leeren Server zu werfen, waere verschenkt. Ist an einem Tag nie
        etwas los, faellt das Wort an dem Tag eben aus."""
        try:
            faellig = await arbeit.tick(
                [g for g in self.guilds if features.is_on_in(g.id, "arbeit")])
        except Exception:
            log.exception("Arbeit-Loop Fehler - laeuft weiter")
            return
        for guild, embed, view, datei in faellig:
            channel = arbeit.kanal_fuer(guild)
            if channel is None:
                log.info("Wort des Tages: kein Kanal auf %s - uebersprungen.",
                         getattr(guild, "name", guild.id))
                continue
            try:
                await self.wordle_aushaengen(guild, channel, embed, view, datei)
            except Exception:
                # BEWUSST breit: ein fehlendes Senderecht in genau einem Kanal
                # darf den Loop nicht dauerhaft anhalten (siehe merchant_loop).
                log.exception("Wort des Tages konnte in #%s nicht gesendet werden",
                              getattr(channel, "name", "?"))

    async def wordle_aushaengen(self, guild, channel, embed, view, datei):
        """Den Aushang zum Wort des Tages wirklich abschicken.

        Steht hier und nicht im Loop, weil das Web-Panel dasselbe braucht -
        mit einer zweiten Kopie waere frueher oder spaeter genau eine davon
        ohne protect_message oder ohne ansage_merken."""
        kwargs = {"embed": embed, "view": view}
        if datei is not None:
            kwargs["file"] = datei
        view.message = await channel.send(**kwargs)
        # Der Aushang muss den ganzen Tag stehen bleiben - in einem
        # Aufraeum-Kanal waere er sonst weg, bevor jemand geraten hat.
        self.protect_message(view.message)
        # Wo die Ansage steht, muss arbeit wissen: das Raten laeuft
        # ueber ein Eingabefeld, und dabei ist interaction.message
        # immer None - ohne diese IDs koennte die Ansage nach dem Sieg
        # nicht auf 'entschieden' umgestellt werden.
        arbeit.raetsel(guild.id).ansage_merken(view.message)
        return view.message

    async def wordle_jetzt(self, gid, cid=0):
        """Das Wort des Tages von Hand ausloesen (Knopf im Web-Panel).

        Gibt einen deutschen Satz zurueck, der im Panel angezeigt wird. Wirft
        ValueError mit dem Grund, wenn es nicht geht - das Panel macht daraus
        eine 400 statt eines nichtssagenden Serverfehlers."""
        guild = self.get_guild(int(gid)) if gid else None
        if guild is None:
            raise ValueError("Server nicht gefunden.")
        if not features.is_on_in(guild.id, "arbeit"):
            raise ValueError("Das Feature 'arbeit' ist auf diesem Server aus.")
        channel = None
        if cid:
            channel = guild.get_channel(int(cid))
            if channel is None:
                raise ValueError("Kanal nicht gefunden.")
        else:
            channel = arbeit.kanal_fuer(guild)
        if channel is None:
            raise ValueError("Kein Kanal fuer das Wort des Tages eingestellt.")
        if not hasattr(channel, "send"):
            raise ValueError("In diesen Kanal kann Flo nicht schreiben.")
        embed, view, datei, frisch = await arbeit.jetzt_starten(guild)
        await self.wordle_aushaengen(guild, channel, embed, view, datei)
        name = getattr(channel, "name", channel.id)
        return (f"Wort des Tages in #{name} gestartet." if frisch
                else f"Der Aushang haengt wieder in #{name} - die Runde von "
                     "heute laeuft weiter (niemandem seine Versuche genommen).")

    @tasks.loop(seconds=LOTTO_TICK_SECONDS)
    async def lotto_loop(self):
        """Prueft den Monatswechsel: ist ein Monat rum, wird gezogen und der
        Gewinner oeffentlich ausgerufen. Sonst No-op (siehe lotto.tick).

        Haelt nur die Uhr die Ziehung auf (die erste Runde nach dem Start
        faellt immer in uhr.START_GNADE), holt _lotto_nachholen sie nach,
        sobald die Uhr stabil ist - nicht erst sechs Stunden spaeter."""
        await self._lotto_runde()
        if lotto.wartet_auf_uhr() and (self._lotto_nachholer is None
                                       or self._lotto_nachholer.done()):
            self._lotto_nachholer = self._spawn(self._lotto_nachholen())

    async def _lotto_nachholen(self):
        """Wartet, bis man der Uhr wieder traut, und zieht dann. Ein neuer
        Sprung mittendrin verlaengert nur das Warten."""
        while lotto.wartet_auf_uhr():
            await asyncio.sleep(LOTTO_NACHHOL_SEKUNDEN)
            if uhr.stabil():
                await self._lotto_runde()

    async def _lotto_runde(self):
        """Eine Lotto-Pruefung: ziehen, wenn faellig, und ausrufen."""
        try:
            res = await lotto.tick()
        except Exception:
            log.exception("Lotto-Loop Fehler - laeuft weiter")
            return
        if res is None:
            return
        content = " ".join(f"<@{u}>" for u in res.winner_ids) or None
        for channel in self._ansage_channels("lotto"):
            try:
                await channel.send(content=content, embed=res.embed)
            except Exception:
                log.exception("Lotto-Ansage konnte in #%s nicht gesendet werden",
                              getattr(channel, "name", "?"))

    @tasks.loop(seconds=SCHULDEN_MAHN_SECONDS)
    async def schulden_mahn_loop(self):
        """Erinnert Schuldner per DM an offene Posten (hoechstens einmal am Tag je
        Person, siehe schulden.mahn_tick)."""
        if not features.is_on("schulden"):
            return
        try:
            await schulden.mahn_tick(self)
        except Exception:
            log.exception("Mahnungs-Loop Fehler - laeuft weiter")

    @tasks.loop(seconds=GIVEAWAY_TICK_SECONDS)
    async def giveaway_loop(self):
        """Lost abgelaufene Giveaways aus und raeumt abgelaufene Assistenten weg.
        Das Modul verkuendet selbst im Ursprungs-Channel (siehe giveaway.tick)."""
        try:
            await giveaway.tick(self)
        except Exception:
            log.exception("Giveaway-Loop Fehler - laeuft weiter")

    @tasks.loop(seconds=STOCK_SAMPLE_SECONDS)
    async def floaktie_market_loop(self):
        """Tastet jede Minute die Server-Aktivitaet ab und bewegt den Kurs:
        Leute im Call + Livestreams + Chat -> rauf, gar nichts -> langsam runter."""
        if not features.is_on("floaktie"):
            return          # Panel-Schalter gilt auch fuer den Kurs-Takt
        guilds = self.aktien_guilds()
        if not guilds:
            # Ohne Server misst der Takt NICHTS - der Kurs stand dann still, ohne
            # dass irgendwo etwas im Log auftauchte. Jetzt sagt er es (einmal).
            if not self._floaktie_guild_warned:
                self._floaktie_guild_warned = True
                log.warning("FloCorp: kein Server zaehlt fuer die Aktie - die "
                            "Aktivitaet kann nicht gemessen werden. Einschalten "
                            "mit 'Flo einstellung aktie_zaehlt an' (GUILD_ID = %s).",
                            GUILD_ID)
            return
        self._floaktie_guild_warned = False
        try:
            await floaktie.sample_and_tick(guilds, dt=STOCK_SAMPLE_SECONDS)
            # Flo schaut sich den Markt an und passt die Bewegung an. Kuemmert sich
            # selbst um den Abstand (KI_ALLE_SEK) - hier nur anstossen.
            try:
                await floaktie.ki_tick(guilds)
            except Exception:
                log.exception("KI-Markt-Analyse fehlgeschlagen - Loop laeuft weiter")
        except Exception:
            log.exception("FloCorp-Markt-Loop Fehler - laeuft weiter")

    @tasks.loop(time=DAILY_REMIND_TIME)
    async def daily_remind_loop(self):
        """Einmal am Tag eine kurze Erinnerung an den Tagesbonus.

        Ausdruecklich je Server einschaltbar (guildcfg 'daily_erinnerung') und
        von Haus aus AUS - eine taegliche Ansage, die keiner bestellt hat, ist
        Spam."""
        if not ECONOMY_ENABLED:
            return
        for guild in self.guilds:
            try:
                if not guildcfg.an(guild.id, "daily_erinnerung"):
                    continue
                if not features.is_on_in(guild.id, "economy"):
                    continue
                channel = self._event_channel(guild)
                if channel is None:
                    continue
                await channel.send(
                    f"🎁 Der **Tagesbonus** wartet – `{ai.bot_name(guild.id)} daily` "
                    f"holt ihn ab. Wer die Serie haelt, bekommt jeden Tag mehr.")
            except Exception:
                log.exception("Daily-Erinnerung in '%s' fehlgeschlagen", guild.name)

    @tasks.loop(time=SHOP_REFRESH_TIME)
    async def shop_refresh_loop(self):
        """Wuerfelt jede Nacht um 2 Uhr die Tagesauswahl des Flo Shops neu (random,
        seltenheits-gewichtet). Ist ein LEGENDAERER Titel dabei, wird das im
        Level-Up-Channel ausgerufen. Faengt alle Fehler ab."""
        try:
            st = await economy.refresh_shop_async(force=True)
            log.info("Flo Shop (2 Uhr) aktualisiert: %d Titel fuer %s.",
                     len(st.get("items", [])), st.get("date", "?"))
            # Ausgerufen wird JEDE Spitzen-Stufe, nicht nur 'legendary'. Sonst
            # bleibt genau das Seltenste still: ein RELIKT taucht im Schnitt nur
            # alle 13 Tage ueberhaupt im Shop auf und niemand erfaehrt davon.
            grenze = titles.RANK.get("legendary", 99)
            highlights = [i for i in st.get("items", [])
                          if titles.RANK.get(i.get("rarity", ""), -1) >= grenze]
            if highlights:
                self._spawn(self._announce_legendary(highlights))
        except Exception:
            log.exception("Shop-Refresh (2 Uhr) fehlgeschlagen - Loop laeuft weiter")
        # Im selben Nacht-Takt die Vermoegenssteuer einziehen: die EINZIGE
        # wiederkehrende Senke der Wirtschaft (siehe economy.TAX_RATE). Getrennter
        # try-Block, damit ein Shop-Fehler die Steuer nicht verschluckt.
        try:
            n, weg = await economy.vermoegenssteuer()
            if n:
                log.info("Vermoegenssteuer eingezogen: %d Konten, %d Coins weg.", n, weg)
        except Exception:
            log.exception("Vermoegenssteuer fehlgeschlagen - Loop laeuft weiter")

    async def _announce_legendary(self, items):
        """Ruft legendaere Shop-Titel oeffentlich aus (nur heute im Angebot!).
        Der Shop ist fuer alle Server derselbe - also erfaehrt es auch jeder."""
        channels = self._ansage_channels("economy")
        if not channels:
            return
        zeilen = []
        for i in items:
            meta = titles.RARITY.get(i.get("rarity", ""), {})
            zeilen.append(f"{meta.get('emoji', '•')} **{i.get('label', i.get('text', '?'))}** "
                          f"· {meta.get('label', '?')} · "
                          f"{numfmt.fmt(i.get('price', 0))} {economy.COIN} "
                          f"(Nr. {i.get('n', '?')})")
        # Titel und Farbe richten sich nach der HOECHSTEN Stufe im Angebot.
        beste = max(items, key=lambda i: titles.RANK.get(i.get("rarity", ""), -1))
        top = titles.RARITY.get(beste.get("rarity", ""), {})
        stufe = str(top.get("label", "Seltener"))
        emb = discord.Embed(
            title=f"{top.get('emoji', '🟡')} {stufe.upper()} im Shop!",
            description="\n".join(zeilen) + f"\n\nNur **heute** – `{ai.bot_name()} shop` 🏃",
            color=discord.Color(int(top.get("color", 0xF1C40F))))
        for channel in channels:
            try:
                await channel.send(embed=emb)
            except Exception:
                log.exception("Legendary-Ansage konnte in #%s nicht gesendet werden",
                              getattr(channel, "name", "?"))

    def _keep_bot_msg(self, m):
        """True = diese Bot-Nachricht ist vom Auto-Loeschen ausgenommen: Level-Up-
        Ansagen (Erfolge sollen sichtbar bleiben) und das aktuelle Musik-Panel
        'Jetzt laeuft' (die Steuer-Buttons muessen den ganzen Song erreichbar bleiben).
        Alte Panels raeumt der Musik-Player beim Songwechsel selbst weg."""
        if self.user is None or m.author.id != self.user.id:
            return False
        # Das Musik-Panel ist eine V2-Nachricht ohne Embed - erkannt wird es an
        # seinen Knoepfen. Nebenbei faellt damit der alte Embed-Titel weg: tote
        # Panels von vor dem Update raeumt das Auto-Loeschen jetzt mit weg.
        if music.ist_panel(m):
            return True
        # Die Clip-Ansage im Voice-Chat: ohne sie hoert Flo nicht mit - die
        # AKTUELLE bleibt auch in einem Aufraeum-Kanal stehen, solange sie zaehlt
        # (clips.ansage_behalten). Ebenso ein Clip, der im Voice-Chat eines
        # privaten Voice liegt (der Clip-Kanal selbst ist nie einer).
        if CLIPS_ENABLED and (clips.ansage_behalten(m) or clips.ist_clip(m)):
            return True
        return bool(m.embeds) and m.embeds[0].title == economy.LEVELUP_EMBED_TITLE

    def _sweepable(self, m):
        """True = diese Nachricht im Auto-Loesch-Channel darf weg. Level-Up-Ansagen,
        das Musik-Panel, angepinnte Nachrichten und aktive Spiele bleiben (wie beim
        Einzel-Auto-Loeschen)."""
        if m.pinned:
            return False
        if m.id in self._protected_msg_ids:
            return False    # laeuft noch (oder in der Gnadenfrist) -> nicht wegraeumen
        if self._keep_bot_msg(m):
            return False
        # Schon fuers Einzel-Loeschen vorgemerkt (_queue_delete)? Dann raeumt
        # autodelete_batch_loop sie gleich weg. Loeschten beide, kam einer zu
        # spaet: 18x "404 Unknown Message" in zwei Wochen Log.
        vorgemerkt = self._pending_deletes.get(getattr(m.channel, "id", None)) or ()
        if any(gemerkt.id == m.id for _ts, gemerkt in vorgemerkt):
            return False
        # ... oder ist ihre Loeschung gerade unterwegs? Dann ist sie aus der
        # Vormerkung schon heraus, aber noch nicht weg.
        if m.id in self._loescht_gerade:
            return False
        return True

    @staticmethod
    def autodelete_ids(guild_id):
        """Die Aufraeum-Kanaele DIESES Servers (Standard: die aus der .env).
        Als set, weil danach nur noch 'ist diese ID dabei' gefragt wird."""
        return set(guildcfg.get(guild_id, "autodelete_channels") or ())

    def _autodelete_fuer(self, message):
        """(ist ein Aufraeum-Kanal, nach wie vielen Sekunden) fuer diese Nachricht."""
        guild = getattr(message, "guild", None)
        if guild is None:
            return False, 0
        if getattr(message.channel, "id", 0) not in self.autodelete_ids(guild.id):
            return False, 0
        return True, guildcfg.get(guild.id, "autodelete_sekunden")

    @tasks.loop(seconds=AUTODELETE_SWEEP_SECONDS)
    async def autodelete_sweep_loop(self):
        """Sicherheitsnetz fuers Auto-Loeschen: raeumt in den konfigurierten Channels
        ALLES weg, was aelter als AUTODELETE_SECONDS ist - auch Altlasten von vor dem
        Start oder Nachrichten, die einen Neustart ueberlebt haben. So bleibt der
        Channel wirklich leer, nicht nur 'ab jetzt'. Erste Runde laeuft sofort beim
        Start (raeumt den Backlog ab)."""
        if not self.gateway_stabil(gnade=0):
            # Netz weg: jede Runde endete in einem vollen Traceback (4x am
            # 20.10.2026). Es laeuft nichts weg - die naechste Runde holt es nach.
            return
        for guild in self.guilds:
            kanaele = self.autodelete_ids(guild.id)
            if not kanaele:
                continue
            alter = guildcfg.get(guild.id, "autodelete_sekunden")
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=alter)
            for cid in kanaele:
                channel = guild.get_channel(cid)
                if channel is None or not hasattr(channel, "purge"):
                    continue
                perms = channel.permissions_for(guild.me)
                if not (perms.view_channel and perms.manage_messages and perms.read_message_history):
                    log.warning(
                        "Auto-Loesch-Sweep: mir fehlen Rechte in #%s (Nachrichten verwalten / "
                        "Verlauf lesen).", getattr(channel, "name", cid),
                    )
                    continue
                try:
                    await channel.purge(limit=AUTODELETE_SWEEP_MAX,
                                        check=self._sweepable, before=cutoff)
                except discord.NotFound:
                    # Schon weg (Einzel-Loeschen oder ein Mensch war schneller) -
                    # genau das Ziel, kein Grund fuer eine Warnung.
                    log.debug("Auto-Loesch-Sweep in #%s: Nachricht schon weg.",
                              getattr(channel, "name", cid))
                except (discord.DiscordServerError, aiohttp.ClientError, OSError,
                        asyncio.TimeoutError) as exc:
                    # Discord ueberlastet (503) oder Netz weg: eine Zeile reicht,
                    # die naechste Runde versucht es sowieso wieder.
                    log.warning("Auto-Loesch-Sweep in #%s: Discord/Netz hakt (%s: %s) "
                                "- naechste Runde.", getattr(channel, "name", cid),
                                type(exc).__name__, str(exc)[:120])
                except discord.HTTPException as exc:
                    log.warning("Auto-Loesch-Sweep in #%s fehlgeschlagen: %s",
                                getattr(channel, "name", cid), exc)
                except Exception:
                    log.exception("Auto-Loesch-Sweep Fehler - laeuft weiter")

    def _queue_delete(self, message, delay):
        """Merkt eine Nachricht fuers gebuendelte Auto-Loeschen vor."""
        self._pending_deletes.setdefault(message.channel.id, []).append(
            (time.monotonic() + delay, message))

    @tasks.loop(seconds=5.0)
    async def autodelete_batch_loop(self):
        """Loescht faellige Auto-Loesch-Nachrichten im Buendel. Geschuetzte
        Nachrichten (aktive Spiele) fallen raus - release_message() raeumt die
        spaeter selbst auf. Schon geloeschte Nachrichten ignoriert der Bulk-Call."""
        now = time.monotonic()
        for cid in list(self._pending_deletes):
            entries = self._pending_deletes.get(cid) or []
            due = [m for ts, m in entries
                   if ts <= now and m.id not in self._protected_msg_ids]
            rest = [(ts, m) for ts, m in entries if ts > now]
            if rest:
                self._pending_deletes[cid] = rest
            else:
                self._pending_deletes.pop(cid, None)
            if not due:
                continue
            channel = due[0].channel
            # Ab hier sind sie aus _pending_deletes heraus - bis der Aufruf
            # zurueck ist, muss der Sweep trotzdem wissen, dass sie gleich weg
            # sind. Sonst holte eine Sweep-Runde, die in dieses await faellt,
            # sie erneut (Rate-Limit-Pause, langsames Netz) und bekam 404.
            unterwegs = {m.id for m in due}
            self._loescht_gerade |= unterwegs
            try:
                for i in range(0, len(due), 100):
                    chunk = due[i:i + 100]
                    try:
                        if len(chunk) == 1:
                            await chunk[0].delete()
                        else:
                            await channel.delete_messages(chunk)
                    except discord.NotFound:
                        pass  # schon weg (Sweep/manuell)
                    except discord.Forbidden:
                        log.warning(
                            "Auto-Loeschen: mir fehlt 'Nachrichten verwalten' in #%s.",
                            getattr(channel, "name", cid))
                    except discord.HTTPException as exc:
                        log.warning("Auto-Loeschen (Buendel) fehlgeschlagen: %s", exc)
                    except Exception as exc:  # noqa: BLE001
                        # Netzwerkfehler (z. B. aiohttp/OSError) sind KEINE HTTPException
                        # und wuerden sonst den ganzen tasks.loop dauerhaft killen.
                        log.warning("Auto-Loeschen (Buendel) unerwartet fehlgeschlagen: %s", exc)
            finally:
                self._loescht_gerade -= unterwegs

    def protect_message(self, message):
        """Meldet eine aktive Spiel-Nachricht beim Auto-Loesch-Schutz an. Nur in den
        Auto-Loesch-Channels noetig (woanders wird ohnehin nichts geloescht). Von den
        Spiel-Modulen (casino, games) aufgerufen, sobald eine Runde startet."""
        if message is None:
            return
        ist_aufraeum, _sek = self._autodelete_fuer(message)
        if not ist_aufraeum:
            return
        self._protected_msg_ids.add(message.id)
        # Laeuft fuer diese Nachricht gerade eine Gnadenfrist, ist sie damit
        # abgesagt: auf der Nachricht laeuft ja wieder etwas. Vorher loeschte
        # _release_after sie nach Ablauf trotzdem weg.
        self._releasing_ids.discard(message.id)

    def release_message(self, message, *, delay = None):
        """Spiel vorbei / keine Reaktion mehr -> Schutz nach kurzer Gnadenfrist
        aufheben und die Nachricht dann wegraeumen. Bis dahin bleibt sie geschuetzt
        (kein Sweep, kein vorzeitiges Loeschen). Mehrfachaufruf ist ungefaehrlich."""
        if message is None or message.id not in self._protected_msg_ids:
            return
        if message.id in self._releasing_ids:
            return  # laeuft schon durch die Gnadenfrist
        self._releasing_ids.add(message.id)
        grace = PROTECT_RELEASE_GRACE if delay is None else delay
        self._spawn(self._release_after(message, grace))

    async def _release_after(self, message, delay):
        """Wartet die Gnadenfrist ab, hebt dann den Schutz auf und loescht die
        Nachricht (best effort)."""
        try:
            await asyncio.sleep(max(0.0, delay))
        finally:
            # Wurde die Nachricht waehrend der Frist ERNEUT geschuetzt (neue
            # Runde auf demselben Panel), hat protect_message unsere ID aus
            # _releasing_ids genommen. Dann bleibt sie stehen.
            erneuert = message.id not in self._releasing_ids
            if not erneuert:
                self._protected_msg_ids.discard(message.id)
                self._releasing_ids.discard(message.id)
        if erneuert:
            return
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.Forbidden:
            log.warning(
                "Auto-Loeschen (Spielende): mir fehlt 'Nachrichten verwalten' in #%s.",
                getattr(message.channel, "name", message.channel.id),
            )
        except discord.HTTPException as exc:
            log.warning("Auto-Loeschen (Spielende) fehlgeschlagen: %s", exc)

    async def _forward_dm_to_owner(self, message):
        """Leitet eine Fremd-DM still an den Besitzer weiter (Flo antwortet dem
        Absender nicht). So sieht der Besitzer Antworten auf seine 'flo dm's."""
        content = (message.content or "").strip()
        if not content and not message.attachments:
            return
        try:
            owner = self.get_user(OWNER_ID) or await self.fetch_user(OWNER_ID)
            # Anhaenge kamen frueher nur als ZAHL an ("📎 1 Anhang") - weder
            # Dateiname noch Link, der Besitzer konnte das Bild also gar nicht
            # ansehen. Und der Text wurde bei 1500 Zeichen kommentarlos
            # abgeschnitten. Jetzt: Links dabei, Kuerzung sichtbar.
            anhaenge = "".join(f"\n📎 {a.filename}: {a.url}"
                               for a in message.attachments[:3])
            if len(message.attachments) > 3:
                anhaenge += f"\n📎 … und {len(message.attachments) - 3} weitere"
            platz = max(200, 1700 - len(anhaenge))
            kopf = content[:platz]
            if len(content) > platz:
                kopf += " …_(gekürzt)_"
            text = (f"📥 **DM von {message.author.display_name}** "
                    f"(`{message.author.id}`):\n{kopf}{anhaenge}")
            text += f"\n-# Antworten: `flo dm {message.author.id} <text>`"
            await owner.send(text)
        except Exception:  # noqa: BLE001 - Weiterleitung ist best effort
            log.exception("DM-Weiterleitung an den Besitzer fehlgeschlagen")

    async def _send_restart_prompt(self, message):
        """Schickt die Neustart-Sicherheitsabfrage (Server ODER Owner-DM)."""
        view = RestartConfirmView(OWNER_ID)
        emb = discord.Embed(
            title="🔄 Kompletten Neustart?",
            description=("Soll ich den **ganzen Bot** neu starten? "
                         "Laufende Musik/Voice wird dabei getrennt."),
            color=discord.Color.orange())
        # basis.antworte: kommt auch ohne die Frage an (geloescht, kein Leserecht) -
        # die Abfrage laeuft auch im Server, nicht nur in der DM. Ein Fehlschlag
        # steht dort schon im Log (dann bleibt view.message None).
        view.message = await basis.antworte(message, embed=emb, view=view)

    async def _handle_owner_dm(self, message):
        """Privatnachrichten des BESITZERS: Admin-Befehle, Restart, Hilfe und
        normaler KI-Chat - ganz ohne 'Flo' davor. Alle anderen DMs beantwortet
        der Bot bewusst nicht (der Aufrufer filtert schon auf OWNER_ID)."""
        content = message.content or ""
        if not content.strip() and not message.attachments:
            return

        if _is_restart(content):
            await self._send_restart_prompt(message)
            return
        if _is_help(content):
            await self._hilfe_senden(message)
            return

        # Tippfehler-Toleranz wie im Server (nur fuer den Befehls-Durchlauf).
        _orig_content = message.content
        try:
            _norm = cmdnorm.normalize(ai.strip_lead(content))
        except Exception:  # noqa: BLE001
            _norm = None
        if _norm is not None:
            message.content = _korrigiert(content, _norm)

        antwort = None
        if ADMIN_ENABLED:
            try:
                antwort = await admin.handle(message)
            except Exception:
                log.exception("Admin-Befehl (DM) fehlgeschlagen")
                antwort = "Da ist gerade etwas schiefgelaufen."
        message.content = _orig_content

        if antwort is not None:
            log.info("Admin-DM von %s: %s", message.author.display_name, content[:80])
            await self._send_reply(message, antwort)
            return

        # Kein Admin-Befehl -> normaler KI-Chat (auch mit Bild).
        if not (AI_ENABLED and features.is_on("ki")):
            return
        ai.note_message(message.channel.id, message.author.display_name, content)
        await self._ki_antwort(message, content, None)

    async def on_message(self, message):
        """Zentrale Nachrichten-Verarbeitung: Auto-Loeschen, passive Spass-Hooks
        (XP, Spiele, Reactions) und - wenn 'Flo' angesprochen wird - Befehle + KI."""
        # Fuer die Dauer DIESER Nachricht merken, welcher Server dran ist. Daran
        # haengt die ganze Ansprache: ai.bot_name(), ai.strip_lead() und die
        # ~180 Stellen, die self._bot_name in einen Text schreiben, schauen hier
        # nach. discord.py bearbeitet jedes Ereignis in einem eigenen Task, der
        # ContextVar gilt also genau hier und faerbt keinen anderen Server ein.
        ai.setze_guild(getattr(message.guild, "id", 0))
        # BotSicht (Web-Panel): den Live-Strom fuettern. BEWUSST ganz oben -
        # vor dem Bot-Check, vor dem Auto-Loeschen, vor allem anderen. Die
        # Ansicht heisst "was Flo sieht", und Flo sieht diese Nachricht genau
        # hier: die eigenen Antworten, die anderer Bots und die, auf die er
        # gleich gar nicht reagiert. Wuerde der Aufruf weiter unten stehen,
        # zeigte das Panel eine gefilterte Wahrheit.
        if WEBPANEL_ENABLED:
            webpanel.sicht_notiere(message)
        # Auto-Loeschen: in konfigurierten Channels ALLE Nachrichten nach kurzer Zeit
        # entfernen. Bewusst GANZ oben (vor dem Bot-Check), damit auch die eigenen
        # Antworten des Bots dort wieder verschwinden. AUSNAHME: Level-Up-Ansagen des
        # Bots bleiben stehen (Erfolge sollen sichtbar bleiben).
        ist_aufraeum, aufraeum_sek = self._autodelete_fuer(message)
        if ist_aufraeum:
            # Level-Up-Ansagen UND das aktuelle Musik-Panel bleiben stehen, alles
            # andere wird nach kurzer Zeit geloescht (gebuendelt, siehe
            # autodelete_batch_loop - schont das Rate-Limit).
            if not self._keep_bot_msg(message):
                self._queue_delete(message, aufraeum_sek)

        if message.author.bot:
            if message.type is discord.MessageType.poll_result:
                # Flos eigene Zitat-Abstimmung gehoert dem Zitate-Modul - die
                # normale Umfrage wuerde sonst ueber das Ergebnis laestern, statt
                # den Sieger zu kueren. Erst danach alle anderen Umfragen.
                if self._zitat_ergebnis(message):
                    self._spawn(zitate.ergebnis(message))
                    return
                self._umfrage_vorbei(message)
                return
            # Flo verachtet fremde Bots: postet ein ANDERER Bot (nicht Flo selbst),
            # laestert Flo mit kleiner Wahrscheinlichkeit (Cooldown steckt in fun).
            if (FUN_ENABLED and message.guild is not None
                    and features.is_on_in(message.guild.id, "chaos")
                    and self.user is not None and message.author.id != self.user.id):
                self._spawn(fun.maybe_roast_bot(message))
            return
        if message.guild is None:
            # Privatnachrichten: NUR der Besitzer bekommt Antworten (Admin-Befehle
            # + KI-Chat). Alle anderen duerfen schreiben - Flo bleibt ihnen
            # gegenueber stumm, LEITET die Nachricht aber an den Besitzer weiter
            # (so werden Antworten auf 'flo dm' sichtbar).
            # Ausnahme: der Ausstieg aus den Voice-Clips ('clip nein' / 'clip ja')
            # gilt auf jedem Server, also auch privat - beantwortet von Flo und
            # NICHT an den Besitzer weitergereicht. Ein Fehler dort darf die
            # Privatnachrichten (auch die Admin-Befehle des Besitzers) nie lahmlegen.
            try:
                if await clips.datenschutz_dm(message):
                    return
            except Exception:  # noqa: BLE001 - dann eben wie jede andere DM
                log.exception("Clips: Ausstieg per Privatnachricht ging nicht")
            if OWNER_ID and message.author.id == OWNER_ID:
                await self._handle_owner_dm(message)
            elif OWNER_ID:
                self._spawn(self._forward_dm_to_owner(message))
            return

        content = message.content or ""
        # Alle Schalter ab hier gelten fuer GENAU DIESEN Server: was der
        # Nachbarserver abgeschaltet hat, geht hier trotzdem.
        _on = features.fuer(message.guild.id)
        # Was Flo von sich aus tut (Launen, Nachhaken), sieht eine Notlage NIE:
        # wer am Boden ist, bekommt keine Laune ab und keine Nachfrage, nur die
        # KI mit ihrer Notlagen-Regel. Gerechnet nur, wenn hier eins davon laeuft
        # - Nachhaken zaehlt schon, wenn das Modul laeuft (siehe unten).
        mit_nachhaken = NACHHAKEN_ENABLED and _on("nachhaken")
        mit_laune = LAUNEN_ENABLED and _on("launen")
        notlage = ((NACHHAKEN_ENABLED or mit_laune or ZITATE_ENABLED or GEBURTSTAGE_ENABLED
                    or MUSIKSTATS_ENABLED or CLIPS_ENABLED) and _ist_notlage(content))
        # Wer gerade am Boden ist, merkt sich basis (72 h, nur im Speicher) -
        # Zitat der Woche, Geburtstage, Wrapped und die Voice-Clips fuehren ihn
        # dann nicht vor.
        # Auch ohne KI (dann laeuft nachhaken nicht, und vorher wusste es
        # sonst keiner).
        if notlage:
            basis.notlage_merken(message.author.id)
        # Und die Person selbst: tagelang keine Nachfrage, egal in welchem
        # Kanal und wie lange der Verlauf dort reicht (nachhaken.notlage) -
        # auch wo Nachhaken gerade aus ist: wird es wieder angeschaltet,
        # liegt sonst ihr Offenes von vorher noch da.
        if notlage and NACHHAKEN_ENABLED:
            try:
                nachhaken.notlage(message.guild.id, message.author.id)
            except Exception:
                log.exception("Nachhaken-Notlage fehlgeschlagen")

        # Kurzzeit-Gedaechtnis: Flo merkt sich den laufenden Chat (auch ohne direkt
        # angesprochen zu sein), damit er dem Gespraech folgen kann, wenn man ihn fragt.
        if AI_ENABLED and content.strip():
            ai.note_message(message.channel.id, message.author.display_name, content)

        # --- Passive Hooks: sehen JEDE Nachricht (vor dem Flo-Trigger) ---
        # XP/Coins fuers Schreiben (laeuft nebenher, blockiert nicht).
        if ECONOMY_ENABLED and _on("economy"):
            self._spawn(economy.on_message(message))
        # Namensverlauf: Discord fuehrt keinen, also schreibt Flo selbst mit.
        # Im Normalfall drei Zeichenketten-Vergleiche - gespeichert wird nur,
        # wenn sich wirklich ein Name geaendert hat (und dann gesammelt).
        if PROFIL_ENABLED and _on("profil"):
            try:
                profil.notiere(message.author, message.guild.id)
            except Exception:
                log.exception("Namensverlauf-Hook fehlgeschlagen")
        # Wort-Zaehler: synchron und billig (reine dict-Arbeit, Speichern debounced).
        if WORDS_ENABLED and _on("words"):
            try:
                words.note_message(message)
            except Exception:
                log.exception("Wort-Zaehler-Hook fehlgeschlagen")
        # Langzeitgedaechtnis: Nachricht in den Puffer. Synchron und billig -
        # die teure KI-Auswertung passiert gebuendelt im gehirn_loop.
        if GEHIRN_ENABLED and _on("gehirn"):
            try:
                gehirn.note_message(message)
            except Exception:
                log.exception("Gedaechtnis-Hook fehlgeschlagen")
        # Er haelt nach: kuendigt hier jemand etwas an ("morgen Pruefung")?
        # Synchron und billig - die KI fragt erst gebuendelt im Alltags-Takt.
        if mit_nachhaken and not notlage:
            try:
                nachhaken.note_message(message)
            except Exception:
                log.exception("Nachhaken-Hook fehlgeschlagen")
        # Flos Laune: hier ist was los. VOR den Spielen und Assistenten, die
        # unten Zaehlen, Quiz-Antworten und eingefuegte Songs schlucken - die
        # sieht laune.nachricht sonst nie, und Flo waere auf einem Server
        # beleidigt, auf dem nur im Zaehl-Kanal geschrieben wird.
        if mit_laune and not notlage:
            try:
                laune.aktiv(message)
            except Exception:
                log.exception("Launen-Hook (aktiv) fehlgeschlagen")
        # Kalorien-Channel: Essensfoto -> automatische Naehrwert-Analyse (nebenher).
        if FOOD_ENABLED and _on("food"):
            self._spawn(food.on_message_passive(message))
        # Giveaway-Assistent: laeuft gerade eine Frage-Runde ('Einsatz?', 'Dauer?'),
        # ist DIESE Nachricht die Antwort darauf - und sonst nichts (kein KI-Geplapper).
        if GIVEAWAY_ENABLED and _on("giveaway"):
            try:
                if await giveaway.on_message_passive(message):
                    return
            except Exception:
                log.exception("Giveaway-Hook fehlgeschlagen")
        # Playlist-Assistent: wer gerade eine Playlist baut, kippt hier Songs
        # und Links rein - keine Befehle, kein KI-Futter. Steht VOR der
        # Ansprache, damit 'flo fertig'/'flo stop' den Assistenten abschliesst
        # statt die Musik zu stoppen.
        if MUSIC_ENABLED and PLAYLISTS_ENABLED and _on("music"):
            try:
                if await playlists.on_message_passive(message):
                    return
            except Exception:
                log.exception("Playlist-Hook fehlgeschlagen")
        # Laufende Spiele/Events (Counting, Quiz-Antwort, Zahlenraten, Schnell-Event).
        # Gibt True zurueck, wenn die Nachricht ein Spielzug war -> dann sind wir fertig.
        if GAMES_ENABLED and _on("games"):
            try:
                if await games.on_message_passive(message):
                    return
            except Exception:
                log.exception("Spiele-Hook fehlgeschlagen")
        # Seltene Zufalls-Einwuerfe / Auto-Reactions (laeuft nebenher).
        if FUN_ENABLED and _on("chaos"):
            self._spawn(fun.on_message_passive(message))

        # --- Ab hier nur, wenn Flo angesprochen wird ---
        angesprochen = bool(ai.trigger_re().search(content))
        if not angesprochen and self.user in message.mentions:
            angesprochen = True
        if not angesprochen:
            angesprochen = _rolle_erwaehnt(message, content)
        # Antwort auf eine Flo-Nachricht zaehlt auch als angesprochen (natuerliches
        # Weiterreden, ohne 'Flo' tippen zu muessen).
        if not angesprochen and message.reference is not None:
            ref = message.reference.resolved
            if (isinstance(ref, discord.Message) and self.user is not None
                    and ref.author.id == self.user.id):
                angesprochen = True
        # Flos Laune zaehlt mit: wer ihn zuspammt, wer ihn links liegen laesst.
        if mit_laune and not notlage:
            try:
                laune.nachricht(message, angesprochen)
            except Exception:
                log.exception("Launen-Hook fehlgeschlagen")
        if not angesprochen:
            # Er haelt nach: ist bei dieser Person etwas faellig, fragt Flo
            # jetzt nach - nebenher. In der Sendepause nicht: das waere Flo,
            # der von sich aus redet.
            if (mit_nachhaken and not notlage
                    and not (ADMIN_ENABLED and admin.is_locked())):
                self._spawn(nachhaken.vielleicht_nachfragen(message))
            # Normale Chat-Nachricht (kein Befehl an Flo): zaehlt als Server-
            # Aktivitaet fuer den Aktienkurs. Nur die HAUPT-Guild - Nachrichten aus
            # fremden Servern haben den Kurs vorher mitbewegt.
            self._note_chat_activity(message)
            return

        # Sendepause (nur der Besitzer schaltet sie per 'Flo sendepause'): ist sie
        # aktiv, blockiert Flo AB HIER alles Interaktive - Befehle UND KI - fuer
        # jeden ausser dem Besitzer. Die passiven Hooks oben (XP, Level, Coins,
        # Wortzaehler, Reactions) sind bewusst schon gelaufen und bleiben erhalten.
        if ADMIN_ENABLED and admin.is_locked() and message.author.id != OWNER_ID:
            # Bis auf zwei: 'flo clip nein' (wie der Knopf 🙅) und 'flo clip aus'
            # (wie 🔇) gelten immer - wer in der Sendepause aussteigt oder das
            # Mikro abdreht, waere danach sonst wieder drin.
            try:
                await clips.ausstieg_in_der_sendepause(message)
            except Exception:  # noqa: BLE001 - die Sendepause bleibt trotzdem still
                log.exception("Clips: Ausstieg in der Sendepause ging nicht")
            return

        # 'Flo restart' / 'Flo neustarten' -> kompletter Neustart, NUR fuer den Besitzer.
        if _is_restart(content):
            if message.author.id != OWNER_ID:
                await self._send_reply(message, discord.Embed(
                    description="Nur mein Besitzer darf mich neu starten. 😉",
                    color=discord.Color.red()))
                return
            await self._send_restart_prompt(message)
            return

        # 'Flo hilfe' / 'Flo befehle' -> interaktives Menue mit Kategorie-Buttons.
        if _is_help(content):
            await self._hilfe_senden(message)
            return

        # 'Flo moderation' / 'Flo musik' -> direkt die passende Hilfe-Kategorie.
        _cat = _help_category_key(content)
        if _cat is not None:
            await self._hilfe_senden(message, _cat)
            return

        # Befehls-Normalisierung: erstes Wort auf Tippfehler/Dialekt korrigieren, damit
        # ALLE Befehle tolerant reagieren. message.content wird nur fuer den Befehls-
        # durchlauf angepasst und danach wiederhergestellt (die KI bekommt das Original).
        _orig_content = message.content
        try:
            _norm = cmdnorm.normalize(ai.strip_lead(content))
        except Exception:  # noqa: BLE001
            _norm = None
        if _norm is not None:
            message.content = _korrigiert(content, _norm)

        # Befehls-Handler der Reihe nach durchgehen. Jeder gibt entweder eine Antwort
        # (Text ODER Embed = Befehl erkannt, fertig) oder None (= naechster ist dran).
        # BEWUSST OHNE channel.typing(): das war ein zusaetzlicher API-Roundtrip VOR
        # jedem Befehl (~100-200 ms Extra-Latenz) - die Spiele antworten schnell
        # genug; nur der (langsame) KI-Fallback tippt weiterhin.
        # Laufzeit-Schalter (Panel): der legt sich ueber das Start-Flag -
        # abgeschaltete Funktionen ueberspringt der Durchlauf. _on prueft dabei
        # GLOBAL und fuer GENAU DIESEN Server (features.fuer): der Nachbarserver
        # darf dieselbe Funktion anhaben. Admin und die Server-Einstellungen
        # bleiben IMMER an (sonst sperrt man sich selbst aus).
        _on = features.fuer(getattr(getattr(message, "guild", None), "id", 0))
        antwort = None
        for enabled, handler in (
            (BAYERN_ENABLED and _on("bayern"), bayern.handle),
            (MOD_ENABLED and _on("mod"), moderation.handle),
            (ADMIN_ENABLED, admin.handle),
            (True, guildcfg.handle),
            # Vor der Musik: 'flo playlist zocken' ist eine gespeicherte Liste,
            # keine YouTube-Suche nach "zocken".
            (MUSIC_ENABLED and PLAYLISTS_ENABLED and _on("music"), playlists.handle),
            (MUSIKSTATS_ENABLED and _on("music"), musikstats.handle),
            (MUSIC_ENABLED and _on("music"), music.handle),
            (VOICE_GAGS_ENABLED and _on("voice"), voicegags.handle),
            (CLIPS_ENABLED and _on("clips"), clips.handle),
            # Ohne-mich gilt IMMER - auch wo Clips hier aus sind, und auch,
            # wenn sie im ganzen Bot nicht laufen (wie nachhaken.datenschutz).
            (True, clips.datenschutz),
            (GAMES_ENABLED and _on("games"), games.handle),
            (CASINO_ENABLED and _on("casino"), casino.handle),
            (ARBEIT_ENABLED and _on("arbeit"), arbeit.handle),
            (LUXUS_ENABLED and _on("luxus"), luxus.handle),
            (HANDEL_ENABLED and _on("handel"), handel.handle),
            (SCHULDEN_ENABLED and _on("schulden"), schulden.handle),
            (STEAL_ENABLED and _on("steal"), steal.handle),
            (MERCHANT_ENABLED and _on("merchant"), merchant.handle),
            (GIVEAWAY_ENABLED and _on("giveaway"), giveaway.handle),
            (LOTTO_ENABLED and _on("lotto"), lotto.handle),
            (FLOAKTIE_ENABLED and _on("floaktie"), floaktie.handle),
            # Aktie AUS: sauberer Hinweis statt Durchfallen an die KI.
            (FLOAKTIE_ENABLED and not _on("floaktie"), floaktie.handle_aus),
            (PROFIL_ENABLED and _on("profil"), profil.handle),
            (UMFRAGE_ENABLED and _on("umfrage"), umfrage.handle),
            # Server-Leben. Zitate MUSS vor media stehen: dessen Quote-Meme
            # machte aus 'flo zitat der woche' sonst ein Bild.
            (ZITATE_ENABLED and _on("zitate"), zitate.handle),
            (GEBURTSTAGE_ENABLED and _on("geburtstage"), geburtstage.handle),
            (LAUNEN_ENABLED and _on("launen"), laune.handle),
            (NACHHAKEN_ENABLED and _on("nachhaken"), nachhaken.handle),
            (TERRARIA_ENABLED and _on("terraria"), terraria.handle),
            (GEHIRN_ENABLED and _on("gehirn"), gehirn.handle),
            # Loeschen geht IMMER - auch wo Nachhaken oder das Gedaechtnis aus
            # ist ('flo nachhaken aus', 'flo vergiss mich'). Sonst bekam die KI
            # den Satz, und das Offene blieb liegen. Hinter gehirn: ist das
            # Gedaechtnis an, fragt es selbst nach.
            (NACHHAKEN_ENABLED, nachhaken.datenschutz),
            (WORDS_ENABLED and _on("words"), words.handle),
            (ECONOMY_ENABLED and _on("economy"), economy.handle),
            (FOOD_ENABLED and _on("food"), food.handle),
            (MEDIA_ENABLED and _on("media"), media.handle),
            (FUN_ENABLED and _on("chaos"), fun.handle),
        ):
            if not enabled:
                continue
            try:
                antwort = await handler(message)
            except Exception:
                log.exception(
                    "Befehl fehlgeschlagen (%s)", getattr(handler, "__module__", "?")
                )
                antwort = "Da ist gerade etwas schiefgelaufen."
            if antwort is not None:
                break

        # Originaltext wiederherstellen: die KI (und alles Weitere) sieht wieder
        # exakt, was der Nutzer geschrieben hat - egal ob korrigiert wurde.
        message.content = _orig_content

        if antwort is not None:
            if any(antwort is s for s in _HANDLED_SENTINELS):
                return  # Modul hat selbst geantwortet (Musik / Casino / Spiele / Economy / Bild / Terraria ...).
            if isinstance(antwort, discord.File):
                log.info("Befehl von %s: [Bild] %s", message.author.display_name, antwort.filename)
            elif isinstance(antwort, discord.Embed):
                log.info("Befehl von %s: [Embed] %s", message.author.display_name, antwort.title or "")
            else:
                log.info("Befehl von %s: %s", message.author.display_name,
                         str(antwort)[:80])
            await self._send_reply(message, antwort)
            return

        # --- KI-Fallback: kein Befehl erkannt -> Flo antwortet wie eine KI ---
        # Das ist normales Reden, kein Befehl -> zaehlt fuer den Aktienkurs.
        self._note_chat_activity(message)
        if not (AI_ENABLED and _on("ki")):
            return
        await self._ki_antwort(message, content, _on)

    async def _ki_antwort(self, message, content, _on):
        """Flo antwortet frei - und zwar GENAU EINMAL, egal was schiefgeht.

        _on ist der Funktionsschalter des Servers (None = Besitzer-DM, dort gilt
        der globale Schalter). Vorher standen Vorbereitung und typing() ausserhalb
        jedes try: warf eins davon, verschwand die Antwort ohne ein Wort. Jetzt
        gibt es genau einen Ausgang, und der sendet immer etwas."""
        an = _on if _on is not None else features.is_on
        in_dm = message.guild is None
        antwort = None
        try:
            # Titel, Ton, Bild, Dialekt - alles Zugabe. Scheitert eins, antwortet
            # Flo eben ohne, statt gar nicht.
            title = tone = ""
            image_url = None
            bavarian = False
            try:
                # Gekaufter Shop-Titel -> Flo spricht den Nutzer damit an. Je
                # seltener der Titel, desto entspannter redet Flo (tone).
                title = economy.get_title(message.author.id) if ECONOMY_ENABLED else ""
                tone = economy.get_tone(message.author.id) if ECONOMY_ENABLED else ""
                # Luxus-Status (Imperator/Thron) schlaegt sich im Tonfall nieder.
                if LUXUS_ENABLED:
                    tone = f"{tone} {luxus.get_tone_extra(message.author.id)}".strip()
                # Bild dabei (Anhang oder in der beantworteten Nachricht)?
                image_url = _first_image_url(message)
                # Dialekt-Modus in diesem Server aktiv? -> Flo antwortet boarisch.
                bavarian = (not in_dm and BAYERN_ENABLED and an("bayern")
                            and bayern.is_on(message.guild.id))
            except Exception:  # noqa: BLE001
                log.exception("KI-Fehler: Vorbereitung der Antwort gescheitert - "
                              "antworte ohne Titel/Ton/Bild")
            log.info("KI-Frage von %s%s%s: %s", message.author.display_name,
                     " [+Bild]" if image_url else "", " [boarisch]" if bavarian else "",
                     content[:150])
            # Klingt die Frage nach Terraria? -> mit ECHTEN Wiki-Daten antworten
            # (Embed mit Bild) statt aus dem Bauch, auch ohne 'terraria' davor.
            if (TERRARIA_ENABLED and an("terraria") and not image_url
                    and terraria.erkennt_frage(content)):
                # Eigene Frist fuer das Wiki: haengt es, antwortet eben die KI
                # (mit ihrer eigenen Frist) - vorher tippte Flo bis zu 90 s.
                wiki = asyncio.ensure_future(
                    terraria.beantworte(message, ai.strip_lead(content) or content))
                res = None
                try:
                    async with _tippen(message.channel):
                        fertig, _ = await asyncio.wait({wiki}, timeout=TERRARIA_FRIST)
                    if wiki in fertig:
                        res = wiki.result()
                    else:
                        log.warning("Terraria-Auto-Antwort zu langsam - antwortet die KI.")
                except Exception:  # noqa: BLE001
                    log.exception("Terraria-Auto-Antwort fehlgeschlagen")
                finally:
                    if not wiki.done():
                        wiki.cancel()
                if res is not None:
                    return  # Terraria hat selbst geantwortet (Embed + Buttons)
            gid = getattr(message.guild, "id", None)
            if image_url:
                anfrage = ai.see_image(
                    content, image_url, author=message.author.display_name,
                    title=title, tone=tone, channel_id=message.channel.id,
                    bavarian=bavarian, gid=gid, uid=message.author.id)
            else:
                anfrage = ai.ask_flo(
                    content, author=message.author.display_name, title=title, tone=tone,
                    channel_id=message.channel.id, bavarian=bavarian,
                    gid=gid, uid=message.author.id)
            # Die Anfrage laeuft SCHON, waehrend Discord die Tipp-Anzeige
            # bestaetigt - vorher stand dieser Roundtrip vor jeder KI-Antwort.
            # Die Frist zaehlt ab JETZT, nicht erst nach der Tipp-Anzeige.
            ende = time.monotonic() + ai.instance.KI_FRIST + 15
            aufgabe = asyncio.ensure_future(anfrage)
            try:
                async with _tippen(message.channel):
                    # Netz unter der Frist in ai.py. asyncio.wait statt wait_for:
                    # das wartet beim Abbruch nicht darauf, dass die Anfrage
                    # wirklich tot ist - genau dort hing der alte Weg bis zu drei
                    # Minuten.
                    fertig, _ = await asyncio.wait(
                        {aufgabe}, timeout=max(0.0, ende - time.monotonic()))
            finally:
                # Auch wenn on_message selbst abgebrochen wird: die Anfrage
                # nicht verwaist weiterlaufen lassen (sie kostet Kontingent).
                if not aufgabe.done() and asyncio.current_task().cancelling():
                    aufgabe.cancel()
            if aufgabe in fertig:
                antwort = aufgabe.result()
            else:
                aufgabe.cancel()
                log.warning("KI-Fehler: Antwort hat die Frist gerissen (%.0f s)",
                            ai.instance.KI_FRIST + 15)
                antwort = ai.instance.MELDUNGEN["zeit"]
        except Exception:  # noqa: BLE001
            log.exception("KI-Fehler: KI-Antwort fehlgeschlagen")
            antwort = ai.instance.MELDUNGEN["unbekannt"]
        if not antwort:
            antwort = random.choice(ai.FloAI._LEER_SPRUECHE)
        log.info("KI-Antwort an %s (%d Zeichen)", message.author.display_name, len(antwort))
        # Flos eigene Antwort ins Gedaechtnis legen -> der naechste Turn hat den Kontext.
        ai.note_message(message.channel.id, ai.bot_name(), antwort, is_bot=True)
        await self._reply_chunks(message, antwort)

    def _zaehlt_fuer_aktie(self, gid):
        """Darf dieser Server den $FLO-Kurs bewegen? (siehe aktien_guilds)."""
        return bool(gid) and guildcfg.an(gid, "aktie_zaehlt") \
            and features.is_on_in(gid, "floaktie")

    def _zitat_ergebnis(self, message):
        """Ist dieses Umfrage-Ergebnis Flos Abstimmung zum Zitat der Woche?

        Nur Flos EIGENE Umfragen (das Ergebnis kommt im Namen dessen, der sie
        gestartet hat). Der Funktionsschalter wird hier bewusst NICHT gefragt:
        schaltet ein Server die Zitate ab, waehrend die Abstimmung laeuft,
        entscheidet das Modul, was mit dem Ergebnis passiert - an die normale
        Umfrage faellt es trotzdem nicht."""
        if not (ZITATE_ENABLED and message.guild is not None
                and self.user is not None and message.author.id == self.user.id):
            return False
        try:
            return bool(zitate.ist_eigene_umfrage(message))
        except Exception:  # noqa: BLE001 - dann eben wie jede andere Umfrage
            log.exception("Zitat-Abstimmung nicht erkennbar")
            return False

    def _umfrage_vorbei(self, message):
        """Eine Umfrage ist abgelaufen -> Flo kommentiert das Ergebnis.

        Nur Flos EIGENE Umfragen (Discord postet das Ergebnis im Namen dessen,
        der sie gestartet hat), und nur, wo Umfragen an sind."""
        if not (UMFRAGE_ENABLED and message.guild is not None
                and self.user is not None and message.author.id == self.user.id
                and features.is_on_in(message.guild.id, "umfrage")
                and not (ADMIN_ENABLED and admin.is_locked())):
            return
        self._spawn(umfrage.ergebnis(message))

    # --- Rechtsklick (Apps-Menue an Nachricht/Person) ------------------------
    RECHTSKLICK_ABKUEHLEN = 20   # Sekunden je Nutzer - ein Rechtsklick kostet KI

    def _rechtsklick_anmelden(self):
        """'Flo, sag was dazu' und 'Als Zitat speichern' (Nachricht) und
        'Roasten' (Person) anmelden.

        Nur auf Servern (in DMs gibt es dort nichts zu kommentieren). Bei
        Discord angemeldet wird im Hintergrund und nur, wenn sich die Befehle
        geaendert haben - siehe _befehle_abgleichen. Angemeldet wird immer,
        auch wenn ein Teil gerade aus ist: sonst gaebe jedes An- und Abschalten
        einen neuen Abgleich mit Discord (_rk_darf sagt dann "abgeschaltet")."""
        nur_server = app_commands.AppCommandContext(guild=True)
        for name, rueckruf in (("Flo, sag was dazu", self._rk_sag_was),
                               ("Als Zitat speichern", self._rk_zitat),
                               ("Roasten", self._rk_roasten)):
            try:
                self.tree.add_command(app_commands.ContextMenu(
                    name=name, callback=rueckruf, allowed_contexts=nur_server))
            except app_commands.CommandAlreadyRegistered:
                pass
        self._spawn(self._befehle_abgleichen())

    async def _befehle_abgleichen(self):
        """Die Rechtsklick-Befehle bei Discord anmelden - nur wenn noetig.

        Jeder Abgleich ist ein Schreibzugriff auf Discords Befehlsliste (mit
        Tageslimit), und Flo startet oft neu. Deshalb merkt sich
        data/befehle.json einen Fingerabdruck; stimmt er, bleibt alles, wie es
        ist."""
        try:
            befehle = [befehl.to_dict(self.tree) for befehl in self.tree.get_commands()]
            abdruck = hashlib.sha256(json.dumps(
                [self.application_id, befehle], sort_keys=True, default=str
            ).encode("utf-8")).hexdigest()
            ablage = store.JsonStore("befehle.json", default={"abdruck": ""})
            if ablage.data.get("abdruck") == abdruck:
                log.info("Rechtsklick-Befehle unveraendert (%d) - kein Abgleich.",
                         len(befehle))
                return
            await self.tree.sync()
            ablage.data["abdruck"] = abdruck
            await ablage.save()
            log.info("Rechtsklick-Befehle bei Discord angemeldet (%d).", len(befehle))
        except discord.HTTPException as exc:
            log.warning("Rechtsklick-Befehle: Discord hat den Abgleich abgelehnt (%s). "
                        "Fehlt der Scope applications.commands? Neu einladen: %s",
                        exc, invite_url())
        except Exception:  # noqa: BLE001 - Rechtsklick ist Zugabe, kein Startgrund
            log.exception("Rechtsklick-Befehle: Abgleich gescheitert")

    async def _rk_darf(self, interaction, schalter, geladen, *, abkuehlen=True):
        """Dieselben Schranken wie im Chat: Server, Sendepause, Funktionsschalter,
        dazu eine kurze Abkuehlzeit (jeder Klick ist ein KI-Aufruf).

        abkuehlen=False fuer Eintraege ohne KI ('Als Zitat speichern'): die
        teilen sich die Abkuehlzeit nicht - zwei Zitate hintereinander sind
        kein Grund fuer "Chill mal", und sie sperren 'Flo, sag was dazu' nicht."""
        abfuhr = None
        uid = interaction.user.id
        if interaction.guild_id is None:
            abfuhr = "Das geht nur auf einem Server, du Einsiedler."
        elif ADMIN_ENABLED and admin.is_locked() and uid != OWNER_ID:
            abfuhr = "Sendepause. Ich red gerade mit keinem - mit dir schon gar nicht."
        elif not (geladen and features.is_on_in(interaction.guild_id, schalter)):
            abfuhr = "Ist auf diesem Server abgeschaltet. Pech gehabt."
        elif abkuehlen:
            rest = (self._rechtsklick_zuletzt.get(uid, float("-inf"))
                    + self.RECHTSKLICK_ABKUEHLEN - time.monotonic())
            if rest > 0:
                abfuhr = f"Chill mal. Noch {int(rest) + 1} s, dann darfst du wieder."
        if abfuhr is None:
            if abkuehlen:
                self._rechtsklick_zuletzt[uid] = time.monotonic()
            return True
        try:
            await interaction.response.send_message(abfuhr, ephemeral=True)
        except discord.HTTPException:
            pass
        return False

    async def _mit_frist(self, anfrage):
        """Eine KI-Anfrage mit derselben Gesamtfrist wie im Chat - und immer
        mit einem Satz am Ende, nie mit None."""
        aufgabe = asyncio.ensure_future(anfrage)
        fertig, _ = await asyncio.wait({aufgabe}, timeout=ai.instance.KI_FRIST + 15)
        if aufgabe not in fertig:
            aufgabe.cancel()
            log.warning("KI-Fehler: Rechtsklick-Antwort hat die Frist gerissen")
            return ai.instance.MELDUNGEN["zeit"]
        try:
            return aufgabe.result() or random.choice(ai.FloAI._LEER_SPRUECHE)
        except Exception:  # noqa: BLE001
            log.exception("KI-Fehler: Rechtsklick-Antwort fehlgeschlagen")
            return ai.instance.MELDUNGEN["unbekannt"]

    # discord.py liest den Typ des Rechtsklicks aus der Annotation des zweiten
    # Parameters - deshalb steht sie hier, gegen die sonstige Gewohnheit.
    async def _rk_sag_was(self, interaction, nachricht: discord.Message):
        """Rechtsklick auf eine Nachricht -> Flo sagt oeffentlich was dazu."""
        if not await self._rk_darf(interaction, "ki", AI_ENABLED):
            return
        try:
            await interaction.response.defer(thinking=True)
        except discord.HTTPException:
            return
        gid = interaction.guild_id
        wer = interaction.user.display_name
        von = getattr(nachricht.author, "display_name", "jemand")
        text = (nachricht.content or "").strip()
        if not text and nachricht.embeds:
            text = (nachricht.embeds[0].description or nachricht.embeds[0].title or "").strip()
        bild = _first_image_url(nachricht)
        if self.user is not None and nachricht.author.id == self.user.id:
            von = "dir selbst"
        if text:
            frage = (f"{wer} zeigt dir eine Nachricht von {von} und will wissen, "
                     f"was du dazu sagst: „{text[:1500]}“")
        else:
            frage = (f"{wer} zeigt dir {'ein Bild' if bild else 'eine Nachricht ohne Text'} "
                     f"von {von} und will wissen, was du dazu sagst.")
        log.info("Rechtsklick 'sag was dazu' von %s auf %s", wer, nachricht.id)
        with ai.guild_kontext(gid):
            if bild:
                anfrage = ai.see_image(frage, bild, author=wer,
                                       channel_id=interaction.channel_id, gid=gid,
                                       uid=interaction.user.id)
            else:
                anfrage = ai.ask_flo(frage, author=wer, channel_id=interaction.channel_id,
                                     gid=gid, uid=interaction.user.id)
            antwort = await self._mit_frist(anfrage)
            ai.note_message(interaction.channel_id, ai.bot_name(), antwort, is_bot=True)
        try:
            await interaction.followup.send(f"-# zu {nachricht.jump_url}\n{antwort}"[:2000])
        except discord.HTTPException:
            log.exception("KI-Fehler: Rechtsklick-Antwort konnte nicht gesendet werden")

    async def _rk_zitat(self, interaction, nachricht: discord.Message):
        """Rechtsklick auf eine Nachricht -> Kandidat fuers Zitat der Woche.
        Ohne Abkuehlzeit: kein KI-Aufruf, und doppelt speichern faengt zitate ab."""
        if not await self._rk_darf(interaction, "zitate", ZITATE_ENABLED,
                                   abkuehlen=False):
            return
        log.info("Rechtsklick 'Als Zitat speichern' von %s auf %s",
                 interaction.user.display_name, nachricht.id)
        try:
            with ai.guild_kontext(interaction.guild_id):
                await zitate.rechtsklick(interaction, nachricht)
        except Exception:  # noqa: BLE001 - die Interaktion bekommt trotzdem ein Wort
            log.exception("Rechtsklick 'Als Zitat speichern' fehlgeschlagen")
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "Da ist was schiefgelaufen. Das Zitat ist nicht gespeichert.",
                        ephemeral=True)
            except discord.HTTPException:
                pass

    async def _rk_roasten(self, interaction, person: discord.Member):
        """Rechtsklick auf eine Person -> Flo roastet sie oeffentlich."""
        if not await self._rk_darf(interaction, "chaos", FUN_ENABLED):
            return
        try:
            await interaction.response.defer(thinking=True)
        except discord.HTTPException:
            return
        if self.user is not None and person.id == self.user.id:
            text = random.choice((
                "Mich roasten? Ich bin der Einzige hier ohne Fehler, du Wurst.",
                "Netter Versuch. Roast dich lieber selbst, da gibt's mehr Material.",
            ))
        else:
            with ai.guild_kontext(interaction.guild_id):
                try:
                    text = await fun.roast_text(person.display_name)
                except Exception:  # noqa: BLE001
                    log.exception("Rechtsklick-Roast fehlgeschlagen")
                    text = f"{person.display_name}, du bist sogar zu langweilig zum Roasten."
        log.info("Rechtsklick 'Roasten' von %s auf %s", interaction.user.display_name,
                 person.display_name)
        try:
            await interaction.followup.send(
                f"{person.mention} {text}"[:2000],
                allowed_mentions=discord.AllowedMentions(users=[person], everyone=False,
                                                         roles=False))
        except discord.HTTPException:
            log.exception("Rechtsklick-Roast konnte nicht gesendet werden")

    def _note_chat_activity(self, message):
        """Zaehlt eine echte Chat-Nachricht fuer den Aktienkurs (keine Befehle,
        und nur von Servern, die fuer die Aktie zaehlen duerfen)."""
        if not (FLOAKTIE_ENABLED and features.is_on("floaktie")):
            return
        gid = getattr(getattr(message, "guild", None), "id", 0)
        if not self._zaehlt_fuer_aktie(gid):
            return
        try:
            floaktie.note_message()
        except Exception:
            log.exception("FloCorp-Nachrichten-Hook fehlgeschlagen")

    async def on_voice_state_update(self, member, before, after):
        """Join-Sounds - und Sofort-Impulse fuer den Aktienkurs (Livestream/Call)."""
        # Flo selbst ist aus dem Voice geflogen: music prueft, ob das ein
        # Rauswurf war (eigenes stop, eigener Neuaufbau und die Selbstheilung
        # von discord.py erkennt es selbst) und laesst ihn dann draussen. Vorher
        # holte ihn der Watchdog nach jeder Mod-Trennung sofort zurueck.
        if (MUSIC_ENABLED and self.user is not None and member.id == self.user.id
                and before.channel is not None and after.channel is None):
            self._spawn(music.flo_getrennt(member.guild.id, before.channel.id))
        if VOICE_GAGS_ENABLED:
            self._spawn(voicegags.on_voice_state_update(member, before, after))
        # Voice-Clips: Flo rein, raus, verschoben oder taub gestellt -> abgleichen
        # (clips schaut selbst, ob es Flo ist).
        if CLIPS_ENABLED:
            self._spawn(clips.voice_state(member, before, after))
        # FloCorp-Aktie: geht ein Livestream AN oder kommt jemand in den Call,
        # schiebt das den Kurs sofort ein Stueck - man muss nicht auf den
        # Minuten-Takt warten.
        if (FLOAKTIE_ENABLED and features.is_on("floaktie")
                and not getattr(member, "bot", False)
                and self._zaehlt_fuer_aktie(getattr(getattr(member, "guild", None), "id", 0))):
            live_neu = getattr(after, "self_stream", False) and not getattr(before, "self_stream", False)
            call_neu = getattr(after, "channel", None) is not None and getattr(before, "channel", None) is None
            if live_neu:
                self._spawn(floaktie.note_stream_start(member))
            elif call_neu:
                self._spawn(floaktie.note_voice_join(member))

    async def on_raw_message_delete(self, payload):
        """Eine Nachricht ist weg (auch eine, die nicht im Cache lag). Die
        Voice-Clips wollen das wissen: ohne ihre Ansage hoert Flo nicht mit -
        eine neue muss her -, und ein Clip, den ein Mod von Hand geloescht hat,
        fliegt aus Index und Bestenliste."""
        if CLIPS_ENABLED:
            clips.geloescht(payload.guild_id, payload.channel_id, {payload.message_id})

    async def on_raw_bulk_message_delete(self, payload):
        """Dasselbe im Buendel ('flo lösch 50', das Auto-Loeschen)."""
        if CLIPS_ENABLED:
            clips.geloescht(payload.guild_id, payload.channel_id, set(payload.message_ids))

    async def on_guild_channel_delete(self, channel):
        """Ein Kanal ist weg. War es der Voice eines Clips, der gerade bei Whisper
        ist (ein TempVoice-Bot raeumt gern mitten im Schnitt auf), bricht auch
        der Upload ab, der schon laeuft - den Clip gibt es dann ohnehin nicht."""
        if CLIPS_ENABLED:
            clips.kanal_geloescht(channel)

    async def on_guild_join(self, guild):
        """Flo wurde auf einen neuen Server eingeladen.

        Dort gilt erstmal ueberall der Standard - Icon-Automatik und Aktien-
        Zaehlung bleiben AUS, bis jemand sie dort einschaltet. Die Farb-Rollen
        legen wir gleich an, damit der erste Titelkauf nicht daran haengt."""
        log.info("Neuer Server: '%s' (ID %s, %s Mitglieder). Einstellungen: "
                 "'%s einstellungen'.", guild.name, guild.id, guild.member_count,
                 ai.bot_name())
        if ECONOMY_ENABLED:
            try:
                await economy.ensure_roles(guild)
            except Exception:
                log.exception("Rarity-Rollen-Setup fehlgeschlagen in '%s'", guild.name)
        # Kurze Begruessung an den Server-Besitzer: sonst erfaehrt niemand, dass
        # es die Einstellungen ueberhaupt gibt (bisher stand das nur im Log).
        self._spawn(self._begruessen(guild))

    async def _begruessen(self, guild):
        """Eine DM an den Server-Besitzer mit dem Noetigsten. Wirft nie."""
        name = ai.bot_name(guild.id)
        # guild.owner ist ein Cache-Nachschlagen - und ohne members-Intent ist
        # der Besitzer beim Beitritt praktisch nie im Cache. Die Begruessung kam
        # deshalb nie an. Notfalls also nachfragen.
        besitzer = getattr(guild, "owner", None)
        if besitzer is None and getattr(guild, "owner_id", None):
            try:
                besitzer = await self.fetch_user(guild.owner_id)
            except Exception:  # noqa: BLE001 - dann eben keine Begruessung
                besitzer = None
        if besitzer is None:
            return
        try:
            emb = discord.Embed(
                title=f"👋 Danke fuers Einladen!",
                description=(
                    f"Ich bin jetzt auf **{guild.name}**. Angesprochen werde ich "
                    f"mit **{name}** – einfach schreiben, kein Slash noetig.\n\n"
                    f"`{name} einstellungen` zeigt alles, was dieser Server selbst "
                    f"festlegen kann: Kanaele, Lautstaerke, Ansprache, welche "
                    f"Funktionen hier laufen.\n"
                    f"`{name} hilfe` listet die Befehle."),
                color=discord.Color.gold())
            emb.set_footer(text="Diese Nachricht kommt genau einmal – beim Einladen.")
            await besitzer.send(embed=emb)
        except Exception:  # noqa: BLE001 - DMs koennen zu sein, nie fatal
            log.debug("Begruessung an den Besitzer von '%s' nicht moeglich",
                      guild.name, exc_info=True)

    async def on_guild_remove(self, guild):
        """Flo wurde von einem Server geworfen - dessen Einstellungen koennen weg.
        Level, Coins und Aktien bleiben: die gehoeren den Leuten, nicht dem Server."""
        log.info("Server verlassen: '%s' (ID %s).", guild.name, guild.id)
        self._current_filename.pop(guild.id, None)
        try:
            await guildcfg.vergessen(guild.id)
        except Exception:
            log.exception("Server-Einstellungen konnten nicht geloescht werden")
        try:
            await features.vergessen(guild.id)
        except Exception:
            log.exception("Server-Schalter konnten nicht geloescht werden")

    def _selbsttests_starten(self):
        """KI und Musik einmal wirklich pruefen - EINMAL pro Prozess.

        on_ready feuert bei jedem Reconnect erneut (scheitert das RESUME, gibt
        es ein neues IDENTIFY). Vorher lief dann jedes Mal beides noch einmal:
        eine LLM-Anfrage vom knappen Kontingent und ein echter yt-dlp/ffmpeg-
        Abruf - und das als lose Tasks ohne Referenz und ohne Fehlermeldung."""
        if self._selbsttest_gelaufen:
            return
        self._selbsttest_gelaufen = True
        if AI_ENABLED:
            # Einmal wirklich nachfragen, statt "KI aktiv" nur zu behaupten.
            # Bisher hing diese Meldung allein daran, dass ein Schluessel in der
            # .env stand - ob er noch gilt und ob es das Modell ueberhaupt noch
            # gibt, hat nie jemand geprueft. Laeuft nebenher und kann den Start
            # nicht kippen; das Ergebnis steht danach im Log.
            self._spawn(ai.selbsttest())
        if MUSIC_ENABLED and SELBSTTEST_MUSIK:
            # Dasselbe fuer die Musik, und aus demselben Grund: "Musik-Feature
            # aktiv" hiess bisher nur, dass yt-dlp, ffmpeg und PyNaCl INSTALLIERT
            # sind. Beim Ausfall am 20.08.2026 loeste yt-dlp sauber auf, ffmpeg
            # bekam vom Ziel aber 403 - im Log stand trotzdem "aktiv", und
            # gemerkt hat es erst jemand im Voice. Der Selbsttest holt echte
            # Ton-Bytes und meldet genau diesen Fall.
            self._spawn(self._musik_selbsttest())

    async def _musik_selbsttest(self):
        """Musik-Selbsttest nebenher - darf den Start nie kippen."""
        try:
            await music.selbsttest()
            await music.spotify_selbsttest()
        except Exception:  # noqa: BLE001 - ein Selbsttest ist nie kritisch
            log.exception("Musik-Selbsttest abgebrochen")

    async def on_ready(self):
        weg = self._gateway_zurueck(neu_angemeldet=True)   # nach verfallener Sitzung
        if weg is not None:
            log.info("Discord-Verbindung neu angemeldet (war %.0f s weg).", weg)
        log.info("Eingeloggt als %s (ID %s)", self.user, self.user.id)
        if MODE in ("check", "once"):
            try:
                if MODE == "check":
                    await self.run_check()
                else:
                    await self.update_icon(force=True)
            finally:
                await self.close()
            return

        # Dauerbetrieb: Loops starten. tasks.loop fuehrt die erste Runde sofort
        # aus, dadurch werden Icon und Status direkt beim Start gesetzt.
        # Bei einem Reconnect feuert on_ready erneut - dank is_running() starten
        # wir die Loops dann nicht doppelt.
        log.info("Flo laeuft auf %d Server(n): %s", len(self.guilds),
                 ", ".join(g.name for g in self.guilds) or "(keinem)")
        self._selbsttests_starten()
        if MUSIC_ENABLED and SELBSTTEST_MUSIK:
            for guild in self.guilds:
                lesbar = [
                    c.name
                    for c in guild.text_channels
                    if c.permissions_for(guild.me).view_channel
                ]
                log.info(
                    "KI aktiv in '%s' - lesbare Text-Channels (%d/%d): %s",
                    guild.name, len(lesbar), len(guild.text_channels),
                    ", ".join(lesbar) or "KEINE - Bot darf keine Channels lesen!",
                )
        for guild in self.guilds:
            kanaele = self.autodelete_ids(guild.id)
            if kanaele:
                log.info(
                    "Auto-Loeschen aktiv in '%s': Channel(s) %s, jeweils nach %.0f s.",
                    guild.name, ", ".join(str(c) for c in sorted(kanaele)),
                    guildcfg.get(guild.id, "autodelete_sekunden"),
                )
        # Rarity-Farb-Rollen direkt beim Start im Server anlegen (idempotent), damit
        # die vier Farben (gruen/blau/lila/gold) sofort existieren - nicht erst beim
        # ersten Kauf. Fehlertolerant: fehlende Rechte sprengen den Start nie.
        if ECONOMY_ENABLED:
            for guild in self.guilds:
                try:
                    await economy.ensure_roles(guild)
                except Exception:
                    log.exception("Rarity-Rollen-Setup fehlgeschlagen in '%s'",
                                  getattr(guild, "name", "?"))
        if not self.icon_loop.is_running():
            self.icon_loop.start()
        if not self.bann_wache_loop.is_running():
            self.bann_wache_loop.start()
        if not self.status_loop.is_running():
            self.status_loop.start()
        if ECONOMY_ENABLED and not self.voice_xp_loop.is_running():
            self.voice_xp_loop.start()
        if MUSIC_ENABLED and not self.voice_heal_loop.is_running():
            self.voice_heal_loop.start()
        # Die Warteschlange von vor dem Neustart zurueckholen - nur einmal je
        # Prozess, ein Reconnect ist kein Neustart.
        if MUSIKZUSTAND_ENABLED and not self._musik_wiederhergestellt:
            self._musik_wiederhergestellt = True
            self._spawn(musikzustand.wiederherstellen(self))
        if (any((LAUNEN_ENABLED, NACHHAKEN_ENABLED, ZITATE_ENABLED,
                 GEBURTSTAGE_ENABLED, MUSIKSTATS_ENABLED))
                and not self.alltag_loop.is_running()):
            self.alltag_loop.start()
        if GAMES_ENABLED and not self.event_loop.is_running():
            self.event_loop.start()
        if MERCHANT_ENABLED and not self.merchant_loop.is_running():
            self.merchant_loop.start()
        if LOTTO_ENABLED and not self.lotto_loop.is_running():
            self.lotto_loop.start()
        if SCHULDEN_ENABLED and not self.schulden_mahn_loop.is_running():
            self.schulden_mahn_loop.start()
        if GIVEAWAY_ENABLED:
            # Client merken und den Mitmach-Knopf (DynamicItem, meldet
            # setup_hook schon an - doppelt ist harmlos) anmelden. Nur EINMAL
            # pro Prozess - on_ready feuert auch bei jedem Reconnect erneut.
            if not self._giveaway_views_ready:
                try:
                    giveaway.register_views(self)
                    self._giveaway_views_ready = True
                except Exception:
                    log.exception("Giveaway-Knoepfe konnten nicht angemeldet werden")
            if not self.giveaway_loop.is_running():
                self.giveaway_loop.start()
        if ARBEIT_ENABLED:
            # Rate-Knopf laufender Wordle-Runden: DynamicItem mit fester
            # custom_id (meldet setup_hook schon an); hier Client merken.
            if not self._arbeit_views_ready:
                try:
                    arbeit.register_views(self)
                    self._arbeit_views_ready = True
                except Exception:
                    log.exception("Wordle-Knoepfe konnten nicht angemeldet werden")
            if not self.arbeit_loop.is_running():
                self.arbeit_loop.start()
        if VOICE_GAGS_ENABLED and not self._soundboard_uebernommen:
            self._soundboard_uebernommen = True
            try:
                await voicegags.altlast_migrieren([g.id for g in self.guilds])
            except Exception:
                log.exception("Soundboard-Uebernahme fehlgeschlagen")
        if GEHIRN_ENABLED and not self.gehirn_loop.is_running():
            self.gehirn_loop.start()
        if FLOAKTIE_ENABLED and not self.floaktie_market_loop.is_running():
            self.floaktie_market_loop.start()
        # Web-Panel starten (idempotent: laeuft nur einmal, egal wie oft on_ready feuert).
        if WEBPANEL_ENABLED:
            self._spawn(webpanel.start(self))
        # Die beiden Aufraeum-Loops laufen IMMER: welche Kanaele aufgeraeumt
        # werden, entscheidet jeder Server selbst - und zwar zur Laufzeit. Frueher
        # hing der Start an der .env, ein spaeter eingestellter Kanal wurde dann
        # bis zum Neustart nicht aufgeraeumt. Ohne Kanaele kostet eine Runde nichts.
        if not self.autodelete_sweep_loop.is_running():
            self.autodelete_sweep_loop.start()
        if not self.autodelete_batch_loop.is_running():
            self.autodelete_batch_loop.start()
        # Wort-Zaehler: einmaliger History-Backfill (neustart-sicher, laeuft im
        # Hintergrund weiter; is_scanning() ist False, sobald alles eingelesen ist).
        if WORDS_ENABLED and words.is_scanning():
            for guild in self.guilds:
                if features.is_on_in(guild.id, "words"):
                    self._spawn(words.backfill(guild))
        if ECONOMY_ENABLED and not self.shop_refresh_loop.is_running():
            # Beim Start einmal sicherstellen, dass der Shop fuer HEUTE gewuerfelt ist
            # (falls der Bot ueber den 2-Uhr-Termin hinweg offline war), dann den
            # naechtlichen 2-Uhr-Task starten.
            try:
                await economy.refresh_shop_async(force=False)
            except Exception:
                log.exception("Shop-Start-Refresh fehlgeschlagen - egal, Loop folgt")
            self.shop_refresh_loop.start()
            # Erinnert an den Tagesbonus - nur dort, wo es eingeschaltet ist.
            if not self.daily_remind_loop.is_running():
                self.daily_remind_loop.start()

    # --- Gateway: steht die Verbindung zu Discord? ---------------------------
    # Wozu: am 20.10.2026 war das Gateway eine gute Minute weg. Waehrenddessen
    # hat der Musik-Watchdog weiter versucht, in den Voice zurueckzukommen (geht
    # ohne Gateway nie), hat nach fuenf Fehlschlaegen aufgegeben und die
    # Warteschlange weggeworfen. Der Status-Loop schrieb 45x "Cannot write to
    # closing transport" ins Log, das Auto-Loeschen vier volle Tracebacks.
    #
    # Gemessen wird an den Events, nicht an is_ready() oder am Websocket:
    # is_ready() bleibt nach dem ersten Start fuer immer True (discord.py setzt
    # es nur in close()/clear() zurueck), und ein offener Websocket heisst noch
    # nicht angemeldet. discord.py 2.7.1 (Client.connect) meldet 'disconnect'
    # bei JEDEM Abriss und jedem gescheiterten Neuversuch; zurueck ist es mit
    # 'resumed' (Sitzung fortgesetzt) oder 'ready' (Neuanmeldung, nachdem die
    # Sitzung verfallen ist - dann erst, wenn der Server-Cache wieder steht).
    def gateway_stabil(self, gnade=GATEWAY_GNADE_SEKUNDEN):
        """True, wenn das Gateway steht - und zwar seit mindestens 'gnade'
        Sekunden. gnade=0 heisst nur: gerade jetzt verbunden."""
        if self._gateway_weg_seit is not None:
            return False
        return time.monotonic() - self._gateway_zurueck_um >= gnade

    def gateway_wackelt(self):
        """Kann eine Voice-Trennung GERADE vom Netz kommen statt von einem Menschen?

        Enger als 'nicht gateway_stabil()', das flo_getrennt vorher fragte:
        dessen 30-s-Gnadenfrist gilt nach JEDEM Resume, auch nach Discords
        routinemaessigem op-7-Reconnect alle paar Stunden. Ein Moderator-
        Rauswurf in diesen 30 s zaehlte nicht, und danach holte der Watchdog
        Flo zurueck in den Kanal. Deshalb:
          - Gateway weg: ja (es kommen ohnehin keine Events);
          - nach einem RESUME nur GATEWAY_NACHLAUF_SEKUNDEN: verpasste Events
            spielt Discord VOR 'resumed' nach, danach ist eine Trennung echt;
          - nach einer NEUANMELDUNG GATEWAY_GNADE_SEKUNDEN: discord.py hat
            dabei seine Voice-Clients weggeworfen (ConnectionState.clear), und
            Discord raeumt die Voice der alten Sitzung erst danach ab."""
        if self._gateway_weg_seit is not None:
            return True
        jetzt = time.monotonic()
        return (jetzt - self._gateway_zurueck_um < GATEWAY_NACHLAUF_SEKUNDEN
                or jetzt - self._gateway_neu_angemeldet_um < GATEWAY_GNADE_SEKUNDEN)

    def _gateway_weg(self):
        """on_disconnect: ab jetzt gilt das Gateway als weg. Feuert bei jedem
        gescheiterten Neuversuch erneut - gezaehlt wird ab dem ERSTEN."""
        if self._gateway_weg_seit is None:
            self._gateway_weg_seit = time.monotonic()
            log.info("Discord-Verbindung weg - Musik-Watchdog, Status und "
                     "Auto-Loeschen warten, bis sie wieder steht.")

    def _gateway_zurueck(self, *, neu_angemeldet=False):
        """on_resumed/on_ready: das Gateway steht wieder. Gibt zurueck, wie
        lange es weg war (None = es war gar nicht weg, z. B. der erste Start).
        neu_angemeldet: zurueck per Neuanmeldung (on_ready), nicht per Resume."""
        if self._gateway_weg_seit is None:
            return None
        jetzt = time.monotonic()
        weg = jetzt - self._gateway_weg_seit
        self._gateway_weg_seit = None
        self._gateway_zurueck_um = jetzt
        if neu_angemeldet:
            self._gateway_neu_angemeldet_um = jetzt
        # Status gleich im naechsten Takt neu setzen: nach einer Neuanmeldung
        # zeigt Discord sonst bis zum naechsten Wechsel den Spruch vom Start.
        self._status_gewechselt = float("-inf")
        return weg

    async def on_disconnect(self):
        """Gateway-Verbindung weg (Internet-Hickup o. Ae.). discord.py versucht
        automatisch, sich wieder zu verbinden - wir merken es uns nur."""
        log.debug("Discord-Verbindung getrennt - versuche automatisch erneut.")
        self._gateway_weg()

    async def on_resumed(self):
        """Sitzung nach einem Verbindungsabbruch wieder aufgenommen - Flo ist zurueck,
        ohne dass der Prozess neu starten musste."""
        weg = self._gateway_zurueck()
        log.info("Discord-Sitzung wieder aufgenommen - Flo ist zurueck online%s.",
                 f" (war {weg:.0f} s weg)" if weg is not None else "")

    async def on_error(self, event_method, *args, **kwargs):
        """Faengt JEDE unbehandelte Ausnahme aus einem Event-Handler ab und loggt sie,
        statt den Bot abstuerzen zu lassen. So bleibt Flo bei einem einzelnen Fehler
        online."""
        log.exception("Unbehandelter Fehler im Event %s - Bot laeuft weiter.", event_method)


client = FloBot(
    intents=intents,
    status=discord.Status.idle,
    activity=discord.CustomActivity(name=WEISHEITEN[0]),
    # Flo darf NIE @everyone/@here oder eine Rolle anpingen - auch dann nicht,
    # wenn der Text aus einer Nutzereingabe stammt. Mehrere Befehle geben die
    # Eingabe woertlich zurueck (economy 'setze', guildcfg 'einstellung',
    # profil 'avatar'), und ohne diese Zeile machte "Flo setze @everyone" aus
    # jedem Nutzer einen Server-Durchsager. Personen-Erwaehnungen bleiben an:
    # die braucht Flo, um jemanden anzusprechen. Zentral hier statt in jedem
    # Modul - sonst vergisst es das naechste.
    allowed_mentions=discord.AllowedMentions(
        everyone=False, roles=False, users=True, replied_user=True),
)

# Modul-Aliasse: die Feature-Module (casino, games, economy, luxus, voicegags)
# rufen den Loesch-Schutz per lazy 'import bot' als bot.protect_message /
# bot.release_message auf - die gebundenen Methoden bleiben deshalb unter ihren
# alten Modul-Namen erreichbar.
protect_message = client.protect_message
release_message = client.release_message

# Und dieselbe Schnittstelle noch einmal ueber laufzeit.py anmelden. Die Module
# holen sie von dort, statt bot zu importieren: ein 'import bot' ist NUR im
# laufenden Bot ein Nachschlagen, ueberall sonst fuehrt es bot.py komplett aus.
# Was das anrichten kann, steht ausfuehrlich im Kopf von laufzeit.py.
laufzeit.anmelden(client=client, protect_message=client.protect_message,
                  release_message=client.release_message)

# Nach einem Verbindungsproblem wartet der Prozess so lange, bevor er sich frisch
# neu startet (per .env RECONNECT_REEXEC_DELAY anpassbar).
RECONNECT_REEXEC_DELAY = float(os.getenv("RECONNECT_REEXEC_DELAY", "15"))


def _reexec_self():
    """Startet den GANZEN Prozess frisch neu (frischer Client, frische Event-Loop) -
    der robusteste Weg zurueck online, falls discord.py die Verbindung gar nicht
    erst aufbauen konnte (z. B. kein Internet beim Start)."""
    argv = list(getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv])
    log.warning("Prozess-Neustart per Re-exec nach Verbindungsproblem: %s", " ".join(argv))
    try:
        os.execv(argv[0], argv)
    except OSError:
        log.exception("Re-exec fehlgeschlagen - beende mit Code 42 (systemd startet neu).")
        os._exit(42)


def main():
    if not TOKEN:
        log.error("DISCORD_TOKEN fehlt in der .env-Datei.")
        time.sleep(float(os.getenv("FLO_FATAL_WARTEN", "300" if IN_DOCKER else "0") or "0"))
        sys.exit(1)
    if not GUILD_ID:
        # KEIN Abbruch mehr: Flo laeuft auf jedem Server, auf den man ihn
        # einlaedt. GUILD_ID sagt nur, wo er zu Hause ist (Icon-Automatik,
        # Aktien-Zaehlung, Ziel der Panel-Ansage). Ohne die laeuft alles
        # andere ganz normal - man muss die zwei Sachen nur selbst einschalten.
        log.warning("GUILD_ID fehlt - Flo laeuft ohne Hauptserver. Icon-Automatik "
                    "und Aktien-Zaehlung sind dann ueberall aus; einschalten mit "
                    "'%s einstellungen'.", ai.bot_name())
    log.info("Starte Bot im Modus: %s", MODE)
    # Bis setup_hook den richtigen Handler anmeldet (der vorher alles sichert),
    # beendet SIGTERM sofort. Noetig, weil Python als PID 1 (Container ohne
    # init) ein SIGTERM ohne Handler schlicht IGNORIERT - docker stop wartete
    # dann 10 s und schoss mit SIGKILL. Vor dem Login gibt es nichts zu sichern.
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except (ValueError, OSError):
        pass
    try:
        # reconnect=True (Standard): discord.py faengt Verbindungsabbrueche im
        # laufenden Betrieb selbst ab und verbindet sich mit Backoff neu.
        client.run(TOKEN, reconnect=True, log_handler=None)
    except (discord.LoginFailure, discord.PrivilegedIntentsRequired):
        # Falscher Token / fehlende Intents -> KEIN Auto-Neustart, das muss der
        # Betreiber beheben (sonst Endlosschleife).
        log.exception("Fataler Konfigurationsfehler - bitte Token/Intents pruefen.")
        # Docker startet einen beendeten Container nach spaetestens einer
        # Minute neu - mit einem kaputten Token waeren das ~60 Logins pro Stunde,
        # und genau dafuer sperrt Discord Tokens. systemd hat dafuer seine
        # wachsenden Pausen (flobot.service), Docker nicht - also hier warten.
        time.sleep(float(os.getenv("FLO_FATAL_WARTEN", "300" if IN_DOCKER else "0") or "0"))
        sys.exit(1)
    except (OSError, discord.GatewayNotFound, discord.ConnectionClosed,
            discord.HTTPException) as exc:
        # Reines Verbindungs-/Netzwerkproblem (kein Internet beim Start, Gateway
        # weg). Im Dauerbetrieb frisch neu starten, statt offline zu bleiben.
        if MODE != "loop":
            log.error("Verbindungsproblem im Modus %s: %s", MODE, exc)
            sys.exit(1)
        log.warning("Verbindungsproblem (%s) - Neustart in %.0fs.", exc, RECONNECT_REEXEC_DELAY)
        time.sleep(RECONNECT_REEXEC_DELAY)
        _reexec_self()


if __name__ == "__main__":
    main()
