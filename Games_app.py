import json
import math
import os
import random
import re
import secrets
import socket
import ssl
import struct
import time
import webbrowser
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit


BASE_DIR = Path(__file__).resolve().parent
BEST_DIR = BASE_DIR / "best"
BEST_DIR.mkdir(exist_ok=True)
BEST_SCORE_FILE = BEST_DIR / "best of snake.txt"
BEST_LOCK = Lock()
ARENA_LOCK = Lock()
ARENA_ROOMS = {}
ARENA_ROOM_PATTERN = re.compile(r"^[A-Z0-9-]{1,16}$")
ARENA_COLORS = ["#55e4bd", "#72b7ff", "#ffca72", "#bd9cff", "#ff7b99"]
ARENA_BOT_TRAIL_POINTS = 28

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", os.environ.get("SNAKE_PORT", "8001")))
TLS_CERT_FILE = os.environ.get("SNAKE_TLS_CERT")
TLS_KEY_FILE = os.environ.get("SNAKE_TLS_KEY")

CELL = 25
DEFAULT_COLUMNS = 36
DEFAULT_ROWS = 32


def read_best_score(default=0):
    if not BEST_SCORE_FILE.exists():
        BEST_SCORE_FILE.write_text(str(default), encoding="utf-8")
    try:
        value = BEST_SCORE_FILE.read_text(encoding="utf-8").strip()
        return int(value) if value else default
    except ValueError:
        return default


def update_best_score(score):
    with BEST_LOCK:
        best = max(read_best_score(), score)
        BEST_SCORE_FILE.write_text(str(best), encoding="utf-8")
        return best


def arena_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def make_arena_bot(name, x, y, color):
    angle = random.uniform(-math.pi, math.pi)
    return {
        "id": f"bot-{name.lower()}",
        "name": name,
        "x": x,
        "y": y,
        "angle": angle,
        "mass": 10.0,
        "score": 0,
        "alive": True,
        "color": color,
        "points": [
            {"x": x - math.cos(angle) * index * 5, "y": y - math.sin(angle) * index * 5}
            for index in range(28)
        ],
    }


def drop_arena_food(room, snake):
    points = snake["points"][::4] or [{"x": snake["x"], "y": snake["y"]}]
    for point in points:
        room["food"].append({
            "id": secrets.token_hex(8),
            "x": point["x"],
            "y": point["y"],
            "color": snake["color"],
            "r": 7,
        })


def advance_arena_bots(room, now):
    elapsed = max(0.0, min(0.5, now - room["bot_updated"]))
    room["bot_updated"] = now
    for bot in room["bots"]:
        if not bot["alive"]:
            continue
        nearest = None
        nearest_distance = 360.0
        for pellet in room["food"]:
            distance = math.hypot(pellet["x"] - bot["x"], pellet["y"] - bot["y"])
            if distance < nearest_distance:
                nearest = pellet
                nearest_distance = distance

        target = bot["angle"]
        if nearest is not None:
            target = math.atan2(nearest["y"] - bot["y"], nearest["x"] - bot["x"])
        if bot["x"] < 180:
            target = 0
        if bot["x"] > 2020:
            target = math.pi
        if bot["y"] < 180:
            target = math.pi / 2
        if bot["y"] > 2020:
            target = -math.pi / 2

        delta = (target - bot["angle"] + math.pi * 3) % (math.pi * 2) - math.pi
        bot["angle"] += max(-3.2 * elapsed, min(3.2 * elapsed, delta))
        previous_x, previous_y = bot["x"], bot["y"]
        bot["x"] = max(18, min(2182, bot["x"] + math.cos(bot["angle"]) * 90 * elapsed))
        bot["y"] = max(18, min(2182, bot["y"] + math.sin(bot["angle"]) * 90 * elapsed))
        distance = math.hypot(bot["x"] - previous_x, bot["y"] - previous_y)
        samples = math.ceil(distance / 5)
        for sample in range(1, samples + 1):
            ratio = sample / samples
            bot["points"].insert(0, {
                "x": previous_x + (bot["x"] - previous_x) * ratio,
                "y": previous_y + (bot["y"] - previous_y) * ratio,
            })
        del bot["points"][ARENA_BOT_TRAIL_POINTS:]

        other_snakes = [
            snake for snake in room["bots"] if snake is not bot and snake["alive"]
        ]
        other_snakes.extend(
            snake for snake in room["players"].values() if snake["alive"]
        )
        for other in other_snakes:
            if any(
                math.hypot(bot["x"] - point["x"], bot["y"] - point["y"]) < 14
                for point in other["points"][8::3]
            ):
                bot["alive"] = False
                drop_arena_food(room, bot)
                break
        if not bot["alive"]:
            continue

        collected = [
            pellet for pellet in room["food"]
            if math.hypot(bot["x"] - pellet["x"], bot["y"] - pellet["y"]) < 20 + pellet["r"]
        ]
        if collected:
            collected_ids = {pellet["id"] for pellet in collected}
            room["food"] = [pellet for pellet in room["food"] if pellet["id"] not in collected_ids]
            bot["mass"] += 0.4 * len(collected)
            bot["score"] += len(collected)
            for _ in collected:
                room["food"].append({
                    "id": secrets.token_hex(8),
                    "x": random.uniform(30, 2170),
                    "y": random.uniform(30, 2170),
                    "color": random.choice(ARENA_COLORS),
                    "r": random.uniform(4, 8),
                })


def sync_arena_player(data):
    room_code = data.get("room")
    player_id = data.get("id")
    if not isinstance(room_code, str) or not ARENA_ROOM_PATTERN.fullmatch(room_code):
        raise ValueError("Invalid room code")
    if not isinstance(player_id, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,40}", player_id):
        raise ValueError("Invalid player id")

    coordinates = (data.get("x"), data.get("y"), data.get("angle"), data.get("mass"))
    if not all(arena_number(value) for value in coordinates):
        raise ValueError("Invalid player coordinates")
    raw_points = data.get("points")
    if not isinstance(raw_points, list) or len(raw_points) > 260:
        raise ValueError("Invalid player trail")
    points = []
    for point in raw_points:
        if not isinstance(point, dict) or not arena_number(point.get("x")) or not arena_number(point.get("y")):
            raise ValueError("Invalid player trail point")
        points.append({
            "x": max(0, min(2200, float(point["x"]))),
            "y": max(0, min(2200, float(point["y"]))),
        })

    name = data.get("name", "Игрок")
    if not isinstance(name, str):
        raise ValueError("Invalid player name")
    name = name.strip()[:16] or "Игрок"
    alive = data.get("alive", True)
    reset = data.get("reset", False)
    if not isinstance(alive, bool) or not isinstance(reset, bool):
        raise ValueError("Invalid player state")

    now = time.time()
    with ARENA_LOCK:
        for old_code, old_room in list(ARENA_ROOMS.items()):
            old_room["players"] = {
                key: value for key, value in old_room["players"].items()
                if now - value["seen"] < 12
            }
            if not old_room["players"] and now - old_room["updated"] > 60:
                del ARENA_ROOMS[old_code]

        room = ARENA_ROOMS.get(room_code)
        if room is None:
            room = {
                "players": {},
                "food": [],
                "updated": now,
                "bot_updated": now,
                "bots": [
                    make_arena_bot(name, random.uniform(250, 1950), random.uniform(250, 1950),
                                   ARENA_COLORS[(index + 1) % len(ARENA_COLORS)])
                    for index, name in enumerate(("Nova", "Orbit", "Pixel", "Mango", "Luna", "Comet", "Rex"))
                ],
            }
            for _ in range(260):
                room["food"].append({
                    "id": secrets.token_hex(8),
                    "x": random.uniform(30, 2170),
                    "y": random.uniform(30, 2170),
                    "color": random.choice(ARENA_COLORS),
                    "r": random.uniform(4, 8),
                })
            ARENA_ROOMS[room_code] = room

        current = room["players"].get(player_id)
        color = current["color"] if current else random.choice(ARENA_COLORS)
        score = 0 if reset or current is None else current["score"]
        player = {
            "id": player_id,
            "name": name,
            "x": max(0, min(2200, float(data["x"]))),
            "y": max(0, min(2200, float(data["y"]))),
            "angle": float(data["angle"]),
            "mass": 10.0 if reset else max(10.0, min(5000.0, float(data["mass"]))),
            "score": score,
            "alive": alive and (reset or current is None or current["alive"]),
            "color": color,
            "points": points,
            "seen": now,
        }
        room["players"][player_id] = player
        advance_arena_bots(room, now)

        died = current is not None and current["alive"] and not alive
        if player["alive"] and not reset:
            opponents = [
                snake for key, snake in room["players"].items()
                if key != player_id and snake["alive"]
            ]
            opponents.extend(bot for bot in room["bots"] if bot["alive"])
            for opponent in opponents:
                if any(
                    math.hypot(player["x"] - point["x"], player["y"] - point["y"]) < 14
                    for point in opponent["points"][8::3]
                ):
                    player["alive"] = False
                    died = True
                    break

        if died:
            drop_arena_food(room, player)

        if player["alive"]:
            remaining_food = []
            collected = 0
            for pellet in room["food"]:
                if math.hypot(player["x"] - pellet["x"], player["y"] - pellet["y"]) < 20 + pellet["r"]:
                    collected += 1
                else:
                    remaining_food.append(pellet)
            room["food"] = remaining_food
            for _ in range(collected):
                player["mass"] = min(5000.0, player["mass"] + 0.4)
                player["score"] += 1
                room["food"].append({
                    "id": secrets.token_hex(8),
                    "x": random.uniform(30, 2170),
                    "y": random.uniform(30, 2170),
                    "color": random.choice(ARENA_COLORS),
                    "r": random.uniform(4, 8),
                })

        room["updated"] = now
        leaderboard = [
            {"name": snake["name"], "score": snake["score"], "bot": False}
            for snake in room["players"].values() if snake["alive"]
        ]
        leaderboard.extend(
            {"name": bot["name"], "score": bot["score"], "bot": True}
            for bot in room["bots"] if bot["alive"]
        )
        leaderboard.sort(key=lambda entry: entry["score"], reverse=True)
        return {
            "players": [
                {key: value for key, value in other.items() if key != "seen"}
                for other in room["players"].values()
            ],
            "bots": room["bots"],
            "leaderboard": leaderboard[:5],
            "food": list(room["food"]),
        }


def make_app_icon(size):
    background = (30, 30, 30)
    snake_color = (0, 220, 220)
    eye_color = (30, 30, 30)
    points = ((0.28, 0.28), (0.72, 0.28), (0.72, 0.50),
              (0.28, 0.50), (0.28, 0.72), (0.68, 0.72))
    segments = []
    for start, end in zip(points, points[1:]):
        ax, ay = start
        bx, by = end
        dx, dy = bx - ax, by - ay
        segments.append((ax, ay, dx, dy, dx * dx + dy * dy))

    radius_squared = 0.065 ** 2
    rows = bytearray()
    for y in range(size):
        py = (y + 0.5) / size
        rows.append(0)
        for x in range(size):
            px = (x + 0.5) / size
            color = background
            for ax, ay, dx, dy, length_squared in segments:
                ratio = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / length_squared))
                offset_x = px - (ax + ratio * dx)
                offset_y = py - (ay + ratio * dy)
                if offset_x * offset_x + offset_y * offset_y <= radius_squared:
                    color = snake_color
                    break
            if (px - 0.70) ** 2 + (py - 0.70) ** 2 < 0.0004:
                color = eye_color
            elif (px - 0.70) ** 2 + (py - 0.75) ** 2 < 0.0004:
                color = eye_color
            rows.extend(color)

    def chunk(name, data):
        return (
            struct.pack(">I", len(data)) + name + data
            + struct.pack(">I", zlib.crc32(name + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows)))
        + chunk(b"IEND", b"")
    )


APP_ICONS = {size: make_app_icon(size) for size in (192, 512)}
APP_ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<rect width="512" height="512" rx="112" fill="#1e1e1e"/>
<path d="M142 155h208v100H162v102h208" fill="none" stroke="#00dcdc" stroke-width="58" stroke-linecap="round" stroke-linejoin="round"/>
<circle cx="345" cy="357" r="13" fill="#1e1e1e"/>
<circle cx="382" cy="357" r="13" fill="#1e1e1e"/>
</svg>"""
APP_MANIFEST = json.dumps({
    "name": "Games",
    "short_name": "Games",
    "description": "Классическая змейка, Snake Arena и Grid Runner",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "any",
    "background_color": "#1e1e1e",
    "theme_color": "#1e1e1e",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
    ],
}, ensure_ascii=False).encode("utf-8")
SERVICE_WORKER = b"""const CACHE_NAME = "games-pwa-v7";
const APP_SHELL = [
  "/", "/classic", "/arena", "/grid", "/manifest.webmanifest",
  "/icon.svg", "/icon-192.png", "/icon-512.png"
];

self.addEventListener("install", event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(APP_SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys
        .filter(key => (key.startsWith("classic-snake-") || key.startsWith("games-pwa-")) &&
          key !== CACHE_NAME)
        .map(key => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== "GET" || url.origin !== self.location.origin ||
      url.pathname.startsWith("/api/")) return;
  if (request.mode !== "navigate" &&
      !["/manifest.webmanifest", "/icon.svg", "/icon-192.png", "/icon-512.png"].includes(url.pathname)) return;

  event.respondWith(
    fetch(request).then(response => {
      if (response.ok) {
        const copy = response.clone();
        return caches.open(CACHE_NAME)
          .then(cache => cache.put(request, copy))
          .then(() => response);
      }
      return response;
    }).catch(() => caches.match(request).then(cached => cached || caches.match("/")))
  );
});
"""
PWA_ASSETS = {
    "/manifest.webmanifest": (APP_MANIFEST, "application/manifest+json; charset=utf-8"),
    "/service-worker.js": (SERVICE_WORKER, "text/javascript; charset=utf-8"),
    "/icon.svg": (APP_ICON.encode("utf-8"), "image/svg+xml"),
    "/icon-192.png": (APP_ICONS[192], "image/png"),
    "/icon-512.png": (APP_ICONS[512], "image/png"),
}

CLASSIC_PAGE = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
  <meta name="theme-color" content="#1e1e1e">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="Games">
  <link rel="manifest" href="/manifest.webmanifest">
  <link rel="icon" href="/icon.svg" type="image/svg+xml">
  <link rel="apple-touch-icon" href="/icon-192.png">
  <title>SNAKE</title>
  <style>
    :root { color-scheme: dark; font-family: system-ui, sans-serif; }
    * { box-sizing: border-box; }
    html, body { width: 100%; height: 100%; margin: 0; overflow: hidden; }
    body { background: #1e1e1e; color: #fff; touch-action: none; }
    canvas { position: fixed; inset: 0; width: 100%; height: 100%; }
    #hud {
      position: absolute; width: 1px; height: 1px; overflow: hidden;
      clip: rect(0, 0, 0, 0); white-space: nowrap;
    }
    #installButton {
      position: fixed; z-index: 3; top: 12px; right: 12px; padding: 10px 12px;
      border: 1px solid rgba(255,255,255,.2); border-radius: 6px;
      background: rgba(30,30,30,.85); color: #fff; font-weight: 700;
    }
    #installButton[hidden], #installHint[hidden], #gameOver[hidden], #restartHint[hidden],
    #pauseOverlay[hidden] { display: none; }
    #installHint {
      position: fixed; z-index: 3; top: 58px; right: 12px; max-width: 260px;
      color: #fff; background: rgba(30,30,30,.85); padding: 6px; font-size: 12px;
    }
    #gameOver {
      position: fixed; z-index: 2; inset: 0; pointer-events: none;
    }
    #gameOverText {
      position: absolute; left: 50%; top: 50%; transform: translate(-50%, 0);
      margin: 0; color: #fff; font: bold 28px "HI!", system-ui, sans-serif;
      white-space: nowrap;
    }
    #restartHint {
      position: absolute; left: 50%; top: calc(50% + 38px); transform: translateX(-50%);
      margin: 0; color: #fff; font: 18px system-ui, sans-serif; white-space: nowrap;
    }
    #pauseOverlay {
      position: fixed; z-index: 2; inset: 0; display: grid; place-content: center;
      gap: 8px; background: rgba(30,30,30,.55); text-align: center; pointer-events: none;
    }
    #pauseOverlay h1 { margin: 0; font: bold 28px "HI!", system-ui, sans-serif; }
    #pauseOverlay p { margin: 0; font: 18px system-ui, sans-serif; }
    button { font: inherit; cursor: pointer; touch-action: manipulation; }
    #touchControls {
      position: fixed; z-index: 2; bottom: max(14px, env(safe-area-inset-bottom));
      right: max(14px, env(safe-area-inset-right)); display: grid;
      grid-template: repeat(2, 58px) / repeat(3, 58px); gap: 5px;
      opacity: .8;
    }
    #touchControls button {
      border: 1px solid #505050; border-radius: 4px;
      background: rgba(30,30,30,.72); color: white; font-size: 22px;
      user-select: none; -webkit-user-select: none;
    }
    #switchGame {
      position: fixed; z-index: 4; top: 12px; left: 12px; padding: 8px 10px;
      border: 1px solid rgba(255,255,255,.2); border-radius: 6px;
      background: rgba(30,30,30,.85); color: #fff; font: 700 13px system-ui, sans-serif;
      text-decoration: none;
    }
    #touchControls [data-dir="up"] { grid-area: 1 / 2; }
    #touchControls [data-dir="left"] { grid-area: 2 / 1; }
    #touchControls [data-dir="down"] { grid-area: 2 / 2; }
    #touchControls [data-dir="right"] { grid-area: 2 / 3; }
    @media (pointer: fine) { #touchControls { display: none; } }
  </style>
</head>
<body>
  <a id="switchGame" href="/">← Игры</a>
  <canvas id="game" aria-label="Игра «Змейка»"></canvas>
  <div id="hud" aria-live="polite">
    Score: <span id="score">0</span>; Best Score: <span id="bestScore">0</span>
  </div>
  <button id="installButton" hidden>Установить приложение</button>
  <div id="installHint" hidden>Для установки PWA откройте страницу по HTTPS.</div>
  <div id="touchControls" aria-label="Управление">
    <button data-dir="up" aria-label="Вверх">▲</button>
    <button data-dir="left" aria-label="Влево">◀</button>
    <button data-dir="down" aria-label="Вниз">▼</button>
    <button data-dir="right" aria-label="Вправо">▶</button>
  </div>
  <section id="pauseOverlay" hidden>
    <h1>Пауза</h1>
    <p>Пробел — продолжить</p>
  </section>
  <section id="gameOver" hidden>
    <h1 id="gameOverText"></h1>
    <p id="restartHint" hidden>Enter / Space — новая игра</p>
  </section>
  <script>
    const canvas = document.querySelector("#game");
    const ctx = canvas.getContext("2d");
    const scoreElement = document.querySelector("#score");
    const bestElement = document.querySelector("#bestScore");
    const gameOverElement = document.querySelector("#gameOver");
    const pauseOverlayElement = document.querySelector("#pauseOverlay");
    const installButton = document.querySelector("#installButton");
    const installHint = document.querySelector("#installHint");

    const WIDTH = 900, HEIGHT = 800, CELL = 25;
    const TICK_MS = 80;
    const columns = WIDTH / CELL, rows = HEIGHT / CELL;
    let pixelRatio = 1, scale = 1, offsetX = 0, offsetY = 0;
    let snake = [], food = null, direction = {x: 1, y: 0}, nextDirection = {x: 1, y: 0};
    let score = 0, bestScore = Number(localStorage.getItem("classicSnakeBest") || 0);
    let playing = false, paused = false, lastTick = 0, restartTimer = null;
    let turnAudioContext = null, audioSupportWarningShown = false;

    function updateHud() {
      scoreElement.textContent = score;
      bestElement.textContent = bestScore;
    }

    function resizeCanvas() {
      pixelRatio = Math.min(devicePixelRatio || 1, 2);
      canvas.width = Math.floor(innerWidth * pixelRatio);
      canvas.height = Math.floor(innerHeight * pixelRatio);
      scale = Math.min(1, innerWidth / WIDTH, innerHeight / HEIGHT);
      offsetX = (innerWidth - WIDTH * scale) / 2;
      offsetY = (innerHeight - HEIGHT * scale) / 2;
      ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
      draw();
    }

    function playTurnClick() {
      const AudioContextConstructor = window.AudioContext || window.webkitAudioContext;
      if (!turnAudioContext) {
        if (!AudioContextConstructor) {
          if (!audioSupportWarningShown) {
            console.warn("Web Audio API is unavailable; turn sounds are disabled.");
            audioSupportWarningShown = true;
          }
          return;
        }
        turnAudioContext = new AudioContextConstructor();
      }

      const play = () => {
        const now = turnAudioContext.currentTime;
        const oscillator = turnAudioContext.createOscillator();
        const gain = turnAudioContext.createGain();
        oscillator.type = "square";
        oscillator.frequency.setValueAtTime(1200, now);
        oscillator.frequency.exponentialRampToValueAtTime(520, now + 0.02);
        gain.gain.setValueAtTime(0.045, now);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.03);
        oscillator.connect(gain);
        gain.connect(turnAudioContext.destination);
        oscillator.start(now);
        oscillator.stop(now + 0.03);
      };

      if (turnAudioContext.state === "suspended") {
        turnAudioContext.resume().then(play).catch(error => {
          console.error("Не удалось включить звук поворота:", error);
        });
      } else {
        play();
      }
    }

    function placeFood() {
      return {
        x: Math.floor(Math.random() * columns),
        y: Math.floor(Math.random() * rows)
      };
    }

    function persistBestScore() {
      localStorage.setItem("classicSnakeBest", String(bestScore));
      fetch("/api/best", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({score: bestScore})
      }).then(response => {
        if (!response.ok) throw new Error(`Best-score save failed: ${response.status}`);
        return response.json();
      }).then(data => {
        bestScore = Math.max(bestScore, data.best);
        localStorage.setItem("classicSnakeBest", String(bestScore));
        updateHud();
      }).catch(error => console.warn("Не удалось сохранить рекорд на сервере:", error));
    }

    async function loadBestScore() {
      try {
        const response = await fetch("/api/best", {cache: "no-store"});
        if (!response.ok) throw new Error(`Best-score request failed: ${response.status}`);
        const data = await response.json();
        if (data.best > bestScore) {
          bestScore = data.best;
          localStorage.setItem("classicSnakeBest", String(bestScore));
        } else if (bestScore > data.best) {
          persistBestScore();
        }
        updateHud();
      } catch (error) {
        console.warn("Не удалось загрузить рекорд с сервера:", error);
      }
    }

    function resetGame() {
      clearTimeout(restartTimer);
      snake = [{x: 10, y: 10}, {x: 9, y: 10}, {x: 8, y: 10}];
      direction = {x: 1, y: 0};
      nextDirection = {x: 1, y: 0};
      score = 0;
      food = placeFood();
      playing = true;
      paused = false;
      pauseOverlayElement.hidden = true;
      lastTick = performance.now();
      gameOverElement.hidden = true;
      updateHud();
      resizeCanvas();
    }

    function setDirection(x, y) {
      if (paused || (x === -direction.x && y === -direction.y) ||
          (x === nextDirection.x && y === nextDirection.y)) return;
      nextDirection = {x, y};
      playTurnClick();
    }

    function endGame() {
      playing = false;
      paused = false;
      pauseOverlayElement.hidden = true;
      document.querySelector("#gameOverText").textContent = `Game Over! Score: ${score}`;
      document.querySelector("#restartHint").hidden = true;
      gameOverElement.hidden = false;
      restartTimer = setTimeout(() => {
        if (!playing) document.querySelector("#restartHint").hidden = false;
      }, 2000);
      draw();
    }

    function moveSnake() {
      direction = nextDirection;
      const head = snake[0];
      const nextHead = {x: head.x + direction.x, y: head.y + direction.y};
      if (nextHead.x < 0 || nextHead.x >= columns || nextHead.y < 0 || nextHead.y >= rows ||
          snake.some(segment => segment.x === nextHead.x && segment.y === nextHead.y)) {
        endGame();
        return;
      }

      snake.unshift(nextHead);
      if (food && nextHead.x === food.x && nextHead.y === food.y) {
        score++;
        if (score > bestScore) {
          bestScore = score;
          persistBestScore();
        }
        food = placeFood();
      } else {
        snake.pop();
      }
      updateHud();
    }

    function draw() {
      ctx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
      ctx.fillStyle = "#1e1e1e";
      ctx.fillRect(0, 0, innerWidth, innerHeight);
      ctx.save();
      ctx.translate(offsetX, offsetY);
      ctx.scale(scale, scale);

      ctx.strokeStyle = "#323232";
      ctx.lineWidth = 1;
      for (let x = 0; x < WIDTH; x += CELL) {
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, HEIGHT);
        ctx.stroke();
      }
      for (let y = 0; y < HEIGHT; y += CELL) {
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(WIDTH, y);
        ctx.stroke();
      }

      snake.forEach(segment => {
        ctx.fillStyle = "#00ffff";
        ctx.fillRect(segment.x * CELL, segment.y * CELL, CELL, CELL);
      });
      if (food) {
        ctx.fillStyle = "#ffff00";
        ctx.fillRect(food.x * CELL, food.y * CELL, CELL, CELL);
      }
      ctx.fillStyle = "#fff";
      ctx.font = 'bold 28px "HI!", system-ui, sans-serif';
      ctx.textBaseline = "top";
      ctx.textAlign = "left";
      ctx.fillText(`Score: ${score}`, 10, 10);
      ctx.fillText(`Best Score: ${bestScore}`, 10, 30);
      ctx.restore();
    }

    function frame(time) {
      if (playing && !paused && time - lastTick >= TICK_MS) {
        lastTick = time;
        moveSnake();
      }
      draw();
      requestAnimationFrame(frame);
    }

    const keyDirections = {
      ArrowUp: [0, -1], w: [0, -1], W: [0, -1],
      ArrowDown: [0, 1], s: [0, 1], S: [0, 1],
      ArrowLeft: [-1, 0], a: [-1, 0], A: [-1, 0],
      ArrowRight: [1, 0], d: [1, 0], D: [1, 0]
    };
    addEventListener("keydown", event => {
      if (event.code === "Space") {
        event.preventDefault();
        if (event.repeat) return;
        if (playing) {
          paused = !paused;
          pauseOverlayElement.hidden = !paused;
          if (!paused) lastTick = performance.now();
        } else if (!document.querySelector("#restartHint").hidden) {
          resetGame();
        }
        return;
      }

      const requestedDirection = keyDirections[event.key];
      if (requestedDirection) {
        event.preventDefault();
        setDirection(...requestedDirection);
      } else if (event.key === "Enter" && !playing &&
                 !document.querySelector("#restartHint").hidden) {
        event.preventDefault();
        resetGame();
      }
    });
    document.querySelectorAll("#touchControls button").forEach(button => {
      button.addEventListener("pointerdown", event => {
        event.preventDefault();
        const directions = {
          up: [0, -1], down: [0, 1], left: [-1, 0], right: [1, 0]
        };
        setDirection(...directions[button.dataset.dir]);
      });
    });

    let swipeStart = null;
    canvas.addEventListener("pointerdown", event => {
      if (event.pointerType === "touch") swipeStart = {x: event.clientX, y: event.clientY};
    });
    canvas.addEventListener("pointerup", event => {
      if (!swipeStart) return;
      const dx = event.clientX - swipeStart.x;
      const dy = event.clientY - swipeStart.y;
      swipeStart = null;
      if (Math.max(Math.abs(dx), Math.abs(dy)) < 20) return;
      if (Math.abs(dx) > Math.abs(dy)) setDirection(Math.sign(dx), 0);
      else setDirection(0, Math.sign(dy));
    });
    document.addEventListener("pointerdown", () => {
      if (!playing && !document.querySelector("#restartHint").hidden) resetGame();
    });
    addEventListener("resize", resizeCanvas);

    let installPrompt = null;
    if (!isSecureContext) {
      installHint.hidden = false;
      installHint.textContent += " Для установки нужен HTTPS.";
    }
    addEventListener("beforeinstallprompt", event => {
      event.preventDefault();
      installPrompt = event;
      installButton.hidden = false;
    });
    installButton.addEventListener("click", async () => {
      if (!installPrompt) return;
      const prompt = installPrompt;
      installPrompt = null;
      try {
        await prompt.prompt();
        await prompt.userChoice;
        installButton.hidden = true;
      } catch (error) {
        console.error("Не удалось установить приложение:", error);
      }
    });
    addEventListener("appinstalled", () => { installButton.hidden = true; });
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/service-worker.js").catch(error => {
        console.error("Не удалось зарегистрировать service worker:", error);
      });
    }

    resizeCanvas();
    resetGame();
    loadBestScore();
    requestAnimationFrame(frame);
  </script>
</body>
</html>
"""

LAUNCHER_PAGE = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="theme-color" content="#10162b">
  <meta name="apple-mobile-web-app-title" content="Games">
  <link rel="manifest" href="/manifest.webmanifest">
  <link rel="icon" href="/icon.svg" type="image/svg+xml">
  <title>Games</title>
  <style>
    * { box-sizing: border-box; }
    html, body { min-height: 100%; margin: 0; }
    body {
      display: grid; place-items: center; padding: 24px; color: white;
      font-family: system-ui, sans-serif;
      background: radial-gradient(circle at 50% 35%, #26365a, #13182b 58%, #090d1a);
    }
    main { width: min(940px, 100%); text-align: center; }
    h1 { margin: 0 0 8px; font-size: clamp(44px, 9vw, 72px); letter-spacing: -3px; }
    main > p { margin: 0 0 30px; color: rgba(255,255,255,.7); }
    .games { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 16px; }
    .game {
      display: flex; min-height: 190px; flex-direction: column; justify-content: center;
      padding: 24px; border: 1px solid rgba(255,255,255,.13); border-radius: 20px;
      color: white; text-align: left; text-decoration: none; background: rgba(8,12,26,.7);
      transition: transform .15s, border-color .15s;
    }
    .game:hover { transform: translateY(-3px); border-color: #70efd0; }
    .game strong { margin-bottom: 10px; font-size: 23px; }
    .game span { color: rgba(255,255,255,.68); line-height: 1.5; }
    .classic strong { color: #00ffff; }
    .arena strong { color: #55e4bd; }
    .grid strong { color: #70efd0; }
  </style>
</head>
<body>
  <main>
    <h1>GAMES</h1>
    <p>Выбери игру</p>
    <section class="games">
      <a class="game classic" href="/classic">
        <strong>Классическая змейка</strong>
        <span>Оригинальное поле, управление и рекорд.</span>
      </a>
      <a class="game arena" href="/arena">
        <strong>Snake Arena</strong>
        <span>Расти на арене, собирай сферы и обгоняй ботов.</span>
      </a>
      <a class="game grid" href="/grid">
        <strong>Grid Runner</strong>
        <span>Создавай тайловые уровни с ловушками и порталами, сохраняй и проходи их.</span>
      </a>
    </section>
  </main>
  <script>
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/service-worker.js").catch(error => {
        console.error("Не удалось зарегистрировать service worker:", error);
      });
    }
  </script>
</body>
</html>
"""

ARENA_PAGE = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
  <meta name="theme-color" content="#10162b">
  <meta name="apple-mobile-web-app-title" content="Games">
  <link rel="manifest" href="/manifest.webmanifest">
  <title>Snake Arena</title>
  <style>
    * { box-sizing: border-box; }
    html, body { width: 100%; height: 100%; margin: 0; overflow: hidden; }
    body { font-family: system-ui, sans-serif; color: white; background: #10162b; touch-action: none; }
    canvas { position: fixed; inset: 0; width: 100%; height: 100%; }
    #back, #boost, #score, #leader, #menu { position: fixed; z-index: 2; }
    #back {
      top: 14px; left: 14px; padding: 9px 12px; color: white;
      background: rgba(8,12,26,.76); border: 1px solid #ffffff25; border-radius: 10px;
      text-decoration: none; font-weight: 800;
    }
    #score {
      display: none; top: 16px; left: 50%; transform: translateX(-50%);
      padding: 8px 14px; border-radius: 12px; background: #080c1abf; font-weight: 800;
    }
    #leader {
      display: none; top: 16px; right: 14px; min-width: 170px; max-width: 230px; padding: 10px 12px;
      border: 1px solid #ffffff18; border-radius: 12px; background: #080c1abf;
      font-size: 12px; line-height: 1.7;
    }
    #leader ol { margin: 4px 0 0; padding-left: 22px; }
    #leader li { display: flex; justify-content: space-between; gap: 12px; }
    #roomStatus { margin-top: 6px; color: #b8c5d8; font-size: 11px; }
    #boost {
      display: none; right: 20px; bottom: max(20px, env(safe-area-inset-bottom));
      width: 86px; height: 64px; border: 1px solid #55e4bd77; border-radius: 18px;
      color: white; background: #153b3abf; font-weight: 900; touch-action: none;
    }
    #menu {
      inset: 0; display: grid; place-items: center; padding: 20px;
      background: radial-gradient(circle, #1d2d49d9, #090d1aee);
    }
    #menu[hidden] { display: none; }
    .card { width: min(420px, 100%); padding: 28px; border: 1px solid #55e4bd44;
      border-radius: 22px; background: #10182bea; text-align: center; }
    h1 { margin: 0 0 10px; color: #55e4bd; font-size: 42px; }
    p { color: #c1ccdc; line-height: 1.5; }
    input, .card button {
      width: 100%; height: 52px; border-radius: 12px; font: inherit; font-weight: 800;
    }
    input { margin: 8px 0; padding: 0 14px; border: 1px solid #ffffff28; color: white; background: #ffffff10; }
    .card button { border: 0; color: #102b25; background: linear-gradient(120deg,#66edc4,#38b99a); cursor: pointer; }
    @media (pointer: fine) { #boost { opacity: .8; } }
  </style>
</head>
<body>
  <canvas id="arena" aria-label="Snake Arena"></canvas>
  <a id="back" href="/">← Games</a>
  <div id="score">Размер: <span>0</span></div>
  <div id="leader"><strong>ТАБЛИЦА ЛИДЕРОВ</strong><ol id="leaderboard"></ol><div id="roomStatus"></div></div>
  <button id="boost" type="button">BOOST</button>
  <section id="menu">
    <div class="card">
      <h1>Snake Arena</h1>
      <p>Играй с 7 ботами и друзьями: введи одинаковый код комнаты (PUBLIC — общая комната).<br>
        Веди мышью или пальцем. Для ускорения зажми пробел или BOOST справа: нужно больше 14 массы, ускорение тратит массу.</p>
      <input id="playerName" maxlength="16" placeholder="ТВОЁ ИМЯ" autocomplete="off">
      <input id="roomCode" maxlength="16" placeholder="КОД КОМНАТЫ" value="PUBLIC" autocomplete="off" aria-label="Код комнаты">
      <button id="play" type="button">НАЧАТЬ ЗАБЕГ</button>
    </div>
  </section>
  <script>
    const canvas = document.querySelector("#arena"), ctx = canvas.getContext("2d");
    const menu = document.querySelector("#menu"), scoreBox = document.querySelector("#score");
    const leader = document.querySelector("#leader"), leaderboard = document.querySelector("#leaderboard");
    const roomStatus = document.querySelector("#roomStatus"), boostButton = document.querySelector("#boost");
    const nameInput = document.querySelector("#playerName"), roomInput = document.querySelector("#roomCode");
    const world = {w: 2200, h: 2200}, colors = ["#55e4bd","#72b7ff","#ffca72","#bd9cff","#ff7b99"];
    const BOT_TRAIL_POINTS = 28;
    const playerId = window.crypto?.randomUUID?.() || `p-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    let dpr = 1, width = innerWidth, height = innerHeight, running = false, boosting = false;
    let mouse = {x: innerWidth, y: innerHeight / 2}, keyboardTarget = null;
    let player, snakes = [], food = [], camera = {x:1100,y:1100}, lastFrame = 0;
    let score = 0, audioContext = null, roomCode = "PUBLIC", syncing = false, pendingArenaSync = null, nextSyncAt = 0;
    let connectionMessage = "", roomPlayers = 0, roomBots = 0;
    function resize() {
      width = innerWidth; height = innerHeight; dpr = Math.min(devicePixelRatio || 1, 2);
      canvas.width = width * dpr; canvas.height = height * dpr;
      ctx.setTransform(dpr,0,0,dpr,0,0);
    }
    function random(min,max) { return min + Math.random() * (max-min); }
    function makeSnake(name,bot,x,y,color) {
      const angle = random(-Math.PI,Math.PI);
      return {name,bot,x,y,angle,target:angle,color,mass:10,alive:true,respawnAt:0,
        points:Array.from({length:28},(_,i)=>({x:x-Math.cos(angle)*i*5,y:y-Math.sin(angle)*i*5}))};
    }
    function spawnFood(count=1) {
      for(let i=0;i<count;i++) food.push({x:random(30,world.w-30),y:random(30,world.h-30),color:colors[Math.random()*colors.length|0],r:random(4,8)});
    }
    async function startGame() {
      const requestedRoom = roomInput.value.trim().toUpperCase() || "PUBLIC";
      if (!/^[A-Z0-9-]{1,16}$/.test(requestedRoom)) {
        menu.querySelector("p").textContent = "Код комнаты: до 16 латинских букв, цифр или дефисов.";
        return;
      }
      const playButton = document.querySelector("#play");
      playButton.disabled = true;
      roomCode = requestedRoom;
      score=0; food=[]; snakes=[]; boosting=false; keyboardTarget=null;
      player=makeSnake(nameInput.value.trim()||"Игрок",false,world.w/2,world.h/2,colors[0]);
      snakes.push(player);
      camera={x:player.x,y:player.y};running=true;lastFrame=performance.now();
      menu.hidden=true;scoreBox.style.display="block";leader.style.display="block";boostButton.style.display="block";
      connectionMessage="Подключаемся…";
      try {
        await syncArena(true);
        nextSyncAt=performance.now()+180;
        requestAnimationFrame(frame);
      } catch(error) {
        console.error("Не удалось подключиться к онлайн-комнате:",error);
        running=false;menu.hidden=false;scoreBox.style.display="none";leader.style.display="none";boostButton.style.display="none";
        menu.querySelector("p").textContent="Не удалось подключиться. Проверь интернет и попробуй снова.";
      } finally {
        playButton.disabled=false;
      }
    }
    async function syncArena(reset=false,alive=true) {
      if(syncing) {
        pendingArenaSync={reset,alive};
        return;
      }
      syncing=true;
      try {
        const response=await fetch("/api/arena",{method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({room:roomCode,id:playerId,name:player.name,x:player.x,y:player.y,angle:player.angle,
            mass:player.mass,score,alive,reset,points:player.points.slice(0,260)})});
        if(!response.ok)throw new Error(`Arena API вернул HTTP ${response.status}`);
        const snapshot=await response.json();
        food=snapshot.food;
        roomPlayers=snapshot.players.filter(item=>item.alive).length;
        const remote=snapshot.players.filter(item=>item.id!==playerId&&item.alive).map(item=>({
          ...item,bot:false,target:item.angle,respawnAt:0
        }));
        const bots=snapshot.bots.map(item=>({...item,bot:true,target:item.angle,respawnAt:0}));
        roomBots=bots.length;
        snakes=[player,...remote,...bots];
        leaderboard.replaceChildren(...snapshot.leaderboard.map((entry,index)=>{
          const row=document.createElement("li"),name=document.createElement("span"),points=document.createElement("span");
          name.textContent=`${index+1}. ${entry.name}${entry.bot?" (бот)":""}`;
          points.textContent=entry.score;
          row.append(name,points);
          return row;
        }));
        const own=snapshot.players.find(item=>item.id===playerId);
        if(own){player.mass=own.mass;score=own.score;player.color=own.color;}
        if(own&&!own.alive&&running) finishRun();
        connectionMessage="";
      } finally {
        syncing=false;
        if(pendingArenaSync) {
          const pending=pendingArenaSync;
          pendingArenaSync=null;
          syncArena(pending.reset,pending.alive).catch(error=>console.error("Не удалось синхронизировать онлайн-комнату:",error));
        }
      }
    }
    function finishRun() {
      if(!running)return;
      running=false;
      menu.hidden=false;
      menu.querySelector("p").textContent=`Забег окончен. Ты собрал сфер: ${score}. Попробуй ещё раз!`;
      menu.querySelector("#play").textContent="ЕЩЁ РАЗ";
      scoreBox.style.display="none";leader.style.display="none";boostButton.style.display="none";
    }
    function respawnBot(snake) {
      snake.x=random(180,world.w-180);snake.y=random(180,world.h-180);
      snake.angle=random(-Math.PI,Math.PI);snake.target=snake.angle;snake.mass=10;snake.alive=true;
      snake.points=Array.from({length:28},(_,i)=>({x:snake.x-Math.cos(snake.angle)*i*5,y:snake.y-Math.sin(snake.angle)*i*5}));
    }
    function playClick() {
      if (!audioContext && window.AudioContext) audioContext = new AudioContext();
      if (!audioContext) return;
      const play=()=>{
        const now=audioContext.currentTime, osc=audioContext.createOscillator(), gain=audioContext.createGain();
        osc.type="triangle"; osc.frequency.setValueAtTime(740,now); osc.frequency.exponentialRampToValueAtTime(420,now+.035);
        gain.gain.setValueAtTime(.035,now); gain.gain.exponentialRampToValueAtTime(.0001,now+.04);
        osc.connect(gain); gain.connect(audioContext.destination); osc.start(now); osc.stop(now+.04);
      };
      if(audioContext.state==="suspended") audioContext.resume().then(play).catch(error=>console.error("Не удалось включить звук:",error));
      else play();
    }
    function steer(snake,dt) {
      if(!snake.alive)return;
      let target=snake.target;
      if(snake.bot) {
        let nearest=null,nearestD=360;
        for(const pellet of food) {
          const d=Math.hypot(pellet.x-snake.x,pellet.y-snake.y);
          if(d<nearestD){nearest=pellet;nearestD=d;}
        }
        if(nearest) target=Math.atan2(nearest.y-snake.y,nearest.x-snake.x);
        if(snake.x<180) target=0;
        if(snake.x>world.w-180) target=Math.PI;
        if(snake.y<180) target=Math.PI/2;
        if(snake.y>world.h-180) target=-Math.PI/2;
        snake.target=target;
      } else target=keyboardTarget ?? Math.atan2(mouse.y-height/2,mouse.x-width/2);
      let delta=(target-snake.angle+Math.PI*3)%(Math.PI*2)-Math.PI;
      snake.angle+=Math.max(-3.2*dt,Math.min(3.2*dt,delta));
      const speed=snake.bot?90:(boosting&&snake.mass>14?155:112);
      snake.x=Math.max(18,Math.min(world.w-18,snake.x+Math.cos(snake.angle)*speed*dt));
      snake.y=Math.max(18,Math.min(world.h-18,snake.y+Math.sin(snake.angle)*speed*dt));
      snake.points.unshift({x:snake.x,y:snake.y});
      const trailLimit=snake.bot?BOT_TRAIL_POINTS:Math.floor(25+snake.mass*2);
      while(snake.points.length>trailLimit) snake.points.pop();
    }
    function update(dt) {
      const now=performance.now();
      snakes.forEach(snake=>{
        if(snake===player)steer(snake,dt);
      });
      if(now>=nextSyncAt&&!syncing) {
        nextSyncAt=now+180;
        syncArena().catch(error=>{
          console.error("Соединение с онлайн-комнатой потеряно:",error);
          connectionMessage="Нет связи с сервером…";
        });
      }
      for(let i=food.length-1;i>=0;i--) {
        const pellet=food[i];
        if(Math.hypot(player.x-pellet.x,player.y-pellet.y)<20+pellet.r)food.splice(i,1);
      }
      if(boosting&&player.mass>10) player.mass=Math.max(10,player.mass-dt*1.1);
      for(const snake of snakes) {
        if(!snake.alive)continue;
        for(const other of snakes) {
          if(other===snake||!other.alive)continue;
          let hit=false;
          for(let i=8;i<other.points.length;i+=3) {
            if(Math.hypot(snake.x-other.points[i].x,snake.y-other.points[i].y)<14){hit=true;break;}
          }
          if(hit) {
            if(snake===player) {
              syncArena(false,false).catch(error=>console.error("Не удалось сообщить серверу о завершении забега:",error));
              finishRun();
              return;
            }
          }
        }
      }
      camera.x+=(player.x-camera.x)*.1; camera.y+=(player.y-camera.y)*.1;
    }
    function screen(x,y) { return {x:width/2+(x-camera.x),y:height/2+(y-camera.y)}; }
    function draw() {
      ctx.fillStyle="#10162b"; ctx.fillRect(0,0,width,height);
      ctx.strokeStyle="rgba(125,155,210,.08)"; ctx.lineWidth=1;
      const start=screen(0,0);
      for(let x=start.x%70;x<width;x+=70){ctx.beginPath();ctx.moveTo(x,0);ctx.lineTo(x,height);ctx.stroke();}
      for(let y=start.y%70;y<height;y+=70){ctx.beginPath();ctx.moveTo(0,y);ctx.lineTo(width,y);ctx.stroke();}
      ctx.strokeStyle="rgba(85,228,189,.4)";ctx.lineWidth=3;ctx.strokeRect(start.x,start.y,world.w,world.h);
      for(const pellet of food) {
        const p=screen(pellet.x,pellet.y);ctx.fillStyle=pellet.color;ctx.shadowColor=pellet.color;ctx.shadowBlur=12;
        ctx.beginPath();ctx.arc(p.x,p.y,pellet.r,0,Math.PI*2);ctx.fill();
      }
      ctx.shadowBlur=0;
      for(const snake of snakes) {
        if(!snake.alive)continue;
        ctx.strokeStyle=snake.color;ctx.lineWidth=18;ctx.lineCap="round";ctx.lineJoin="round";ctx.beginPath();
        snake.points.forEach((point,i)=>{const p=screen(point.x,point.y);if(i===0)ctx.moveTo(p.x,p.y);else ctx.lineTo(p.x,p.y);});
        ctx.stroke(); const head=screen(snake.x,snake.y);
        ctx.fillStyle="#fff";ctx.beginPath();ctx.arc(head.x,head.y,4,0,Math.PI*2);ctx.fill();
        ctx.fillStyle="#fff";ctx.font="bold 13px system-ui";ctx.textAlign="center";ctx.fillText(snake.name,head.x,head.y-19);
      }
      if(running) {
        scoreBox.querySelector("span").textContent=score;
        roomStatus.textContent=`${roomCode} · ${Math.max(0,roomPlayers-1)} игроков · ${roomBots} ботов${connectionMessage?` · ${connectionMessage}`:""}`;
      }
    }
    function frame(time) {
      const dt=Math.min(.04,(time-lastFrame)/1000||0);lastFrame=time;
      if(running) update(dt);
      draw();
      if(running) requestAnimationFrame(frame);
    }
    document.querySelector("#play").addEventListener("click",()=>{playClick();startGame();});
    addEventListener("mousemove",event=>{keyboardTarget=null;mouse={x:event.clientX,y:event.clientY};});
    addEventListener("touchmove",event=>{keyboardTarget=null;if(event.touches.length)mouse={x:event.touches[0].clientX,y:event.touches[0].clientY};},{passive:true});
    addEventListener("keydown",event=>{
      if(event.code==="Space"){event.preventDefault();boosting=true;}
      const dirs={ArrowUp:-Math.PI/2,ArrowDown:Math.PI/2,ArrowLeft:Math.PI,ArrowRight:0,KeyW:-Math.PI/2,KeyS:Math.PI/2,KeyA:Math.PI,KeyD:0};
      if(dirs[event.code]!==undefined&&player){event.preventDefault();keyboardTarget=dirs[event.code];}
    });
    addEventListener("keyup",event=>{if(event.code==="Space")boosting=false;});
    boostButton.addEventListener("pointerdown",event=>{event.preventDefault();boosting=true;});
    boostButton.addEventListener("pointercancel",()=>{boosting=false;});
    addEventListener("pointerup",()=>{boosting=false;});
    addEventListener("blur",()=>{boosting=false;});
    addEventListener("resize",resize);
    resize();draw();
    if("serviceWorker" in navigator)navigator.serviceWorker.register("/service-worker.js").catch(error=>console.error("Не удалось зарегистрировать service worker:",error));
  </script>
</body>
</html>
"""

GRID_PAGE = r"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
  <meta name="theme-color" content="#101725">
  <meta name="apple-mobile-web-app-title" content="Games">
  <link rel="manifest" href="/manifest.webmanifest">
  <title>Grid Runner</title>
  <style>
    * { box-sizing:border-box; }
    html,body { width:100%;height:100%;margin:0;overflow:hidden; }
    body { color:#eef4ff;background:#101725;font-family:system-ui,sans-serif;touch-action:none; }
    #scene { position:fixed;inset:0;width:100%;height:100%; }
    #back,#toolbar,#status,#touchJump {
      position:fixed;z-index:2;border:1px solid #ffffff26;border-radius:12px;
      color:#eef4ff;background:#101725dd;backdrop-filter:blur(8px);
    }
    #back { top:12px;left:12px;padding:8px 12px;text-decoration:none;font-weight:800; }
    #toolbar { top:12px;left:50%;transform:translateX(-50%);display:flex;gap:6px;max-width:calc(100vw - 130px);overflow:auto;padding:6px; }
    #toolbar button { flex:none;padding:7px 10px;border:0;border-radius:8px;color:#eef4ff;background:#ffffff12;font:inherit;font-weight:750; }
    #toolbar button.selected { color:#101725;background:#70efd0; }
    #status { top:68px;left:50%;transform:translateX(-50%);max-width:calc(100vw - 24px);padding:6px 12px;font-size:13px;text-align:center; }
    #touchJump { right:18px;bottom:18px;width:78px;height:60px;font-weight:900;color:#70efd0; }
    #controls {
      position:fixed;z-index:2;left:50%;bottom:12px;transform:translateX(-50%);
      display:flex;gap:7px;padding:6px;border:1px solid #ffffff26;border-radius:12px;
      background:#101725dd;backdrop-filter:blur(8px);
    }
    #controls button { padding:8px 11px;border:0;border-radius:8px;color:#eef4ff;background:#ffffff12;font:inherit;font-weight:750; }
    #controls button:hover,#toolbar button:hover { background:#ffffff28; }
    #controls button.primary { color:#101725;background:#70efd0; }
    @media (max-width:700px) {
      #toolbar { top:60px;left:8px;right:8px;max-width:none;transform:none; }
      #status { top:112px; }
      #controls { left:8px;right:8px;bottom:8px;transform:none;justify-content:center;flex-wrap:wrap; }
      #controls button { padding:7px 8px;font-size:12px; }
      #touchJump { bottom:90px; }
    }
  </style>
</head>
<body>
  <canvas id="scene" aria-label="Grid Runner editor and game"></canvas>
  <a id="back" href="/">← Games</a>
  <nav id="toolbar" aria-label="Инструменты редактора">
    <button data-tool="1">Блок 1</button><button data-tool="2" class="selected">Шип 2</button>
    <button data-tool="3">Прыжок 3</button><button data-tool="4">Быстрее 4</button>
    <button data-tool="5">Медленнее 5</button><button data-tool="6">Переворот 6</button>
    <button data-tool="7">Малый 7</button><button data-tool="8">Обычный 8</button>
    <button data-tool="9">Планер 9</button><button data-tool="10">Шип ◀</button>
    <button data-tool="11">Шип ▼</button><button data-tool="12">Шип ▶</button>
    <button data-tool="13">Импульс Q</button><button data-tool="14">Прыгун</button>
    <button data-tool="15">Волна E</button><button data-tool="16">Бустер</button>
  </nav>
  <div id="status">Редактор · ←/→ — камера · держи ЛКМ + → — автопостановка · W↑ A← S↓ D→ — поворот шипа</div>
  <footer id="controls">
    <button id="modeButton" type="button">ИГРАТЬ</button>
    <button id="saveButton" type="button">СОХРАНИТЬ</button>
    <button id="loadButton" type="button">ЗАГРУЗИТЬ</button>
    <button id="restartButton" type="button" hidden>ЗАНОВО</button>
  </footer>
  <button id="touchJump" type="button" hidden>JUMP</button>
  <script>
    const canvas=document.querySelector("#scene"),ctx=canvas.getContext("2d");
    const statusBox=document.querySelector("#status"),toolbar=document.querySelector("#toolbar");
    const WIDTH=960,HEIGHT=540,TILE=30,GRID_W=2000,GRID_H=18,LEVEL_KEY="gridRunnerLevelV1";
    const EMPTY=0,BLOCK=1,SPIKE=2,PAD=3,FAST=4,SLOW=5,FLIP=6,SMALL=7,NORMAL=8;
    const SPIKE_RIGHT=10,SPIKE_DOWN=11,SPIKE_LEFT=12,IMPULSE=13,HOPPER=14,WAVE=15,BOOSTER=16;
    const spikeTypes=[SPIKE,SPIKE_RIGHT,SPIKE_DOWN,SPIKE_LEFT];
    const portalTypes=[FLIP,SMALL,NORMAL,9,IMPULSE,HOPPER,WAVE,BOOSTER];
    const modeTypes={9:"glider",[IMPULSE]:"impulse",[HOPPER]:"hopper",[WAVE]:"wave",[BOOSTER]:"booster"};
    const colors={1:"#4b6074",2:"#ff637d",3:"#68f2a0",4:"#58b8ff",5:"#ffc665",6:"#d77bff",7:"#56e4df",8:"#ffee6c",9:"#ff9a59",13:"#82a5ff",14:"#ff79bc",15:"#5dffd7",16:"#ffb35e"};
    const validTypes=new Set([BLOCK,SPIKE,PAD,FAST,SLOW,FLIP,SMALL,NORMAL,9,SPIKE_RIGHT,SPIKE_DOWN,SPIKE_LEFT,IMPULSE,HOPPER,WAVE,BOOSTER]);
    let dpr=1,scale=1,offsetX=0,offsetY=0,cameraX=0,selected=SPIKE,mode="editor",blocks=new Map(),keys=new Set();
    let paintingButton=null,lastPointer=null,lastPaintCell="";
    let player=null,attempts=1,activeEffects=new Set(),spaceHeld=false,jumpRequested=false,finished=false,lastFrame=0;
    function keyOf(x,y){return `${x}:${y}`;}
    function getBlock(x,y){if(x<0||x>=GRID_W||y<0||y>=GRID_H)return EMPTY;return blocks.get(keyOf(x,y))||(y===GRID_H-1?BLOCK:EMPTY);}
    function setBlock(x,y,type){
      if(x<0||x>=GRID_W||y<0||y>=GRID_H||y===GRID_H-1)return;
      const key=keyOf(x,y);if(type===EMPTY)blocks.delete(key);else blocks.set(key,type);
    }
    function resize(){
      dpr=Math.min(devicePixelRatio||1,2);const ratio=Math.min(innerWidth/WIDTH,innerHeight/HEIGHT);
      scale=ratio;offsetX=(innerWidth-WIDTH*scale)/2;offsetY=(innerHeight-HEIGHT*scale)/2;
      canvas.width=Math.round(innerWidth*dpr);canvas.height=Math.round(innerHeight*dpr);
      ctx.setTransform(dpr,0,0,dpr,0,0);draw();
    }
    function toWorld(clientX,clientY){
      const rect=canvas.getBoundingClientRect();return {x:(clientX-rect.left-offsetX)/scale+cameraX,y:(clientY-rect.top-offsetY)/scale};
    }
    function paintAtPointer(){
      if(mode!=="editor"||paintingButton===null||!lastPointer)return;
      const point=toWorld(lastPointer.x,lastPointer.y),gx=Math.floor(point.x/TILE),gy=Math.floor(point.y/TILE);
      const cell=`${paintingButton}:${gx}:${gy}`;if(cell===lastPaintCell)return;lastPaintCell=cell;
      setBlock(gx,gy,paintingButton===2?EMPTY:selected);draw();
    }
    function getCollisions(rect){
      const hits=[],sx=Math.max(0,Math.floor(rect.x/TILE)-1),ex=Math.min(GRID_W-1,Math.floor((rect.x+rect.w)/TILE)+1);
      const sy=Math.max(0,Math.floor(rect.y/TILE)-1),ey=Math.min(GRID_H-1,Math.floor((rect.y+rect.h)/TILE)+1);
      for(let gy=sy;gy<=ey;gy++)for(let gx=sx;gx<=ex;gx++){
        const type=getBlock(gx,gy);if(type===EMPTY)continue;
        const tile={x:gx*TILE,y:gy*TILE,w:TILE,h:TILE};
        if(rect.x<tile.x+tile.w&&rect.x+rect.w>tile.x&&rect.y<tile.y+tile.h&&rect.y+rect.h>tile.y)hits.push({type,tile});
      }
      return hits;
    }
    function drawBlock(type,x,y){
      const color=colors[type]||"#ffffff";ctx.fillStyle=color;
      if(spikeTypes.includes(type)){
        ctx.beginPath();
        if(type===SPIKE){ctx.moveTo(x,y+TILE);ctx.lineTo(x+TILE/2,y);ctx.lineTo(x+TILE,y+TILE);}
        else if(type===SPIKE_RIGHT){ctx.moveTo(x,y);ctx.lineTo(x,y+TILE);ctx.lineTo(x+TILE,y+TILE/2);}
        else if(type===SPIKE_DOWN){ctx.moveTo(x,y);ctx.lineTo(x+TILE,y);ctx.lineTo(x+TILE/2,y+TILE);}
        else{ctx.moveTo(x+TILE,y);ctx.lineTo(x+TILE,y+TILE);ctx.lineTo(x,y+TILE/2);}
        ctx.closePath();ctx.fill();return;
      }
      if(portalTypes.includes(type)){
        ctx.globalAlpha=.35;ctx.fillRect(x+3,y+3,TILE-6,TILE-6);ctx.globalAlpha=1;
        ctx.strokeStyle=color;ctx.lineWidth=3;ctx.beginPath();ctx.ellipse(x+TILE/2,y+TILE/2,TILE*.22,TILE*.43,0,0,Math.PI*2);ctx.stroke();return;
      }
      ctx.fillRect(x+1,y+1,TILE-2,TILE-2);
      if(type===PAD){ctx.fillStyle="#eafff3";ctx.fillRect(x+7,y+6,TILE-14,4);}
    }
    function draw(){
      ctx.setTransform(dpr,0,0,dpr,0,0);ctx.fillStyle="#101725";ctx.fillRect(0,0,innerWidth,innerHeight);
      ctx.save();ctx.translate(offsetX,offsetY);ctx.scale(scale,scale);
      ctx.fillStyle="#152133";ctx.fillRect(0,0,WIDTH,HEIGHT);
      const start=Math.max(0,Math.floor(cameraX/TILE)-1),end=Math.min(GRID_W,Math.ceil((cameraX+WIDTH)/TILE)+1);
      for(let gx=start;gx<end;gx++)for(let gy=0;gy<GRID_H;gy++){
        const type=getBlock(gx,gy);if(type!==EMPTY)drawBlock(type,gx*TILE-cameraX,gy*TILE);
      }
      if(mode==="editor"){
        ctx.strokeStyle="#ffffff13";ctx.lineWidth=1;
        for(let x=0;x<=WIDTH;x+=TILE){ctx.beginPath();ctx.moveTo(x,0);ctx.lineTo(x,HEIGHT);ctx.stroke();}
        for(let y=0;y<=HEIGHT;y+=TILE){ctx.beginPath();ctx.moveTo(0,y);ctx.lineTo(WIDTH,y);ctx.stroke();}
        ctx.fillStyle="#eaf3ff";ctx.font="14px system-ui";ctx.fillText("ЛКМ + → — автопостановка · ПКМ — стирать · W/A/S/D — направление шипа · стрелки — прокрутка",14,25);
        const sel=colors[selected];ctx.fillStyle=sel||"#fff";ctx.fillText(`Выбрано: ${selected}`,14,47);
      }else if(player){
        ctx.fillStyle="#ffe76c";ctx.shadowColor="#ffe76c";ctx.shadowBlur=14;
        ctx.fillRect(player.x-cameraX,player.y,player.w,player.h);ctx.shadowBlur=0;
        ctx.fillStyle="#ffffff";ctx.font="14px system-ui";
        ctx.fillText(`Попытка ${attempts} · режим ${player.kind}`,WIDTH-210,28);
        if(finished){ctx.fillStyle="#101725cc";ctx.fillRect(0,0,WIDTH,HEIGHT);ctx.fillStyle="#70efd0";ctx.font="bold 38px system-ui";ctx.textAlign="center";ctx.fillText("УРОВЕНЬ ПРОЙДЕН",WIDTH/2,HEIGHT/2);ctx.font="16px system-ui";ctx.fillText("Нажми «Заново» или выйди в редактор",WIDTH/2,HEIGHT/2+34);ctx.textAlign="left";}
      }
      ctx.restore();
    }
    function selectTool(type){
      selected=type;toolbar.querySelectorAll("[data-tool]").forEach(button=>button.classList.toggle("selected",Number(button.dataset.tool)===type));
    }
    function saveLevel(){
      const data=[...blocks].map(([key,type])=>{const [x,y]=key.split(":").map(Number);return [x,y,type];});
      try{localStorage.setItem(LEVEL_KEY,JSON.stringify({version:1,blocks:data}));statusBox.textContent="Уровень сохранён на этом устройстве.";}
      catch(error){console.error("Не удалось сохранить уровень:",error);statusBox.textContent="Ошибка сохранения. Освободи место в браузере.";}
    }
    function loadLevel(){
      try{
        const raw=localStorage.getItem(LEVEL_KEY);if(!raw){statusBox.textContent="Сохранённого уровня пока нет.";return;}
        const data=JSON.parse(raw);if(data.version!==1||!Array.isArray(data.blocks))throw new Error("Неверный формат уровня.");
        const next=new Map();
        for(const row of data.blocks){
          if(!Array.isArray(row)||row.length!==3)continue;
          const [x,y,type]=row;if(Number.isInteger(x)&&Number.isInteger(y)&&validTypes.has(type)&&x>=0&&x<GRID_W&&y>=0&&y<GRID_H-1)next.set(keyOf(x,y),type);
        }
        blocks=next;statusBox.textContent="Уровень загружен.";draw();
      }catch(error){console.error("Не удалось загрузить уровень:",error);statusBox.textContent="Не удалось загрузить сохранение уровня.";}
    }
    function resetPlayer(){
      player={x:100,y:HEIGHT-3*TILE,w:TILE,h:TILE,vy:0,speed:6,gravity:1,kind:"runner",small:false};
      cameraX=0;activeEffects.clear();finished=false;
    }
    function startGame(){
      mode="play";attempts=1;spaceHeld=false;jumpRequested=false;resetPlayer();
      toolbar.hidden=true;document.querySelector("#modeButton").textContent="РЕДАКТОР";
      document.querySelector("#saveButton").hidden=true;document.querySelector("#loadButton").hidden=true;
      document.querySelector("#restartButton").hidden=false;
      document.querySelector("#touchJump").hidden=false;
      statusBox.textContent="Пробел/JUMP — действие · R — заново · Esc — редактор";lastFrame=performance.now();draw();
    }
    function toEditor(){
      mode="editor";player=null;finished=false;toolbar.hidden=false;
      document.querySelector("#modeButton").textContent="ИГРАТЬ";
      document.querySelector("#saveButton").hidden=false;document.querySelector("#loadButton").hidden=false;
      document.querySelector("#restartButton").hidden=true;
      document.querySelector("#touchJump").hidden=true;
      statusBox.textContent="Редактор · ←/→ — камера · держи ЛКМ + → — автопостановка · W↑ A← S↓ D→ — поворот шипа";draw();
    }
    function restart(){
      if(mode!=="play"){startGame();return;}
      attempts++;resetPlayer();lastFrame=performance.now();draw();
    }
    function rotateSpike(type){return spikeTypes[(spikeTypes.indexOf(type)+1)%spikeTypes.length];}
    function orientSpike(key){
      const orientation={w:SPIKE,a:SPIKE_LEFT,s:SPIKE_DOWN,d:SPIKE_RIGHT}[key];
      if(orientation===undefined)return;
      if(spikeTypes.includes(selected))selectTool(orientation);
      if(lastPointer){
        const point=toWorld(lastPointer.x,lastPointer.y),gx=Math.floor(point.x/TILE),gy=Math.floor(point.y/TILE);
        if(spikeTypes.includes(getBlock(gx,gy)))setBlock(gx,gy,orientation);
      }
      draw();
    }
    function processPlayer(dt){
      if(!player||finished)return;
      const prev={x:player.x,y:player.y,w:player.w,h:player.h};
      const support=getCollisions({...player,y:player.y+player.gravity}).some(hit=>hit.type===BLOCK);
      if(jumpRequested){
        if(player.kind==="impulse"){player.gravity*=-1;player.vy=0;}
        else if(player.kind==="hopper")player.vy=-10*player.gravity;
        else if((player.kind==="runner"||player.kind==="booster")&&support)player.vy=-10*(player.kind==="booster"?1.5:1)*player.gravity;
      }
      jumpRequested=false;
      let nextVy;
      if(player.kind==="glider"){
        const acceleration=player.gravity*.7-(spaceHeld?player.gravity*1.2:0);
        nextVy=Math.max(-18,Math.min(18,player.vy+acceleration*dt*60));
      }
      else if(player.kind==="wave")nextVy=spaceHeld?-8:8;
      else nextVy=player.vy+player.gravity*.7*dt*60;
      player.y+=(player.vy+nextVy)*.5*dt*60;player.vy=nextVy;
      let collisions=getCollisions(player);
      for(const hit of collisions){
        if(hit.type!==BLOCK)continue;
        if(player.gravity===1&&player.vy>0&&prev.y+prev.h<=hit.tile.y){player.y=hit.tile.y-player.h;player.vy=0;}
        else if(player.gravity===-1&&player.vy<0&&prev.y>=hit.tile.y+TILE){player.y=hit.tile.y+TILE;player.vy=0;}
      }
      player.x+=player.speed*dt*60;collisions=getCollisions(player);
      const effects=new Set(collisions.map(hit=>hit.type).filter(type=>[PAD,FAST,SLOW,FLIP,SMALL,NORMAL,...portalTypes].includes(type)));
      const newlyEntered=new Set([...effects].filter(type=>!activeEffects.has(type)));activeEffects=effects;
      const dead=collisions.some(hit=>spikeTypes.includes(hit.type)||
        (hit.type===BLOCK&&!((player.gravity===1&&player.y+player.h===hit.tile.y)||(player.gravity===-1&&player.y===hit.tile.y+TILE))));
      if(dead||player.y>HEIGHT+500+TILE||player.y<-player.h){attempts++;resetPlayer();return;}
      if(newlyEntered.has(PAD))player.vy=-20*player.gravity;
      if(newlyEntered.has(FAST))player.speed=6*1.7;
      if(newlyEntered.has(SLOW))player.speed=6*.6;
      if(newlyEntered.has(FLIP)){player.gravity*=-1;player.vy*=-1;}
      const centerX=player.x+player.w/2,centerY=player.y+player.h/2;
      if(newlyEntered.has(SMALL)){player.small=true;player.kind="runner";player.w=player.h=TILE/2;}
      if(newlyEntered.has(NORMAL)){player.small=false;player.kind="runner";player.w=player.h=TILE;}
      for(const [type,kind] of Object.entries(modeTypes)){
        if(newlyEntered.has(Number(type))){player.kind=kind;player.small=false;player.w=player.h=TILE;player.vy=0;break;}
      }
      player.x=centerX-player.w/2;player.y=centerY-player.h/2;
      if(player.x+player.w>=GRID_W*TILE){player.x=GRID_W*TILE-player.w;finished=true;}
      cameraX=Math.max(0,Math.min(player.x+player.w/2-WIDTH/3,GRID_W*TILE-WIDTH));
    }
    function frame(time){
      if(mode==="play"){const dt=Math.min(.04,(time-lastFrame)/1000||0);lastFrame=time;processPlayer(dt);}
      if(mode==="editor"){
        if(keys.has("ArrowLeft"))cameraX-=10;
        if(keys.has("ArrowRight"))cameraX+=10;
        cameraX=Math.max(0,Math.min(cameraX,GRID_W*TILE-WIDTH));
        paintAtPointer();
      }
      draw();requestAnimationFrame(frame);
    }
    toolbar.addEventListener("click",event=>{const button=event.target.closest("[data-tool]");if(button)selectTool(Number(button.dataset.tool));});
    canvas.addEventListener("pointerdown",event=>{
      if(mode!=="editor")return;
      lastPointer={x:event.clientX,y:event.clientY};
      if(event.button===1){
        const point=toWorld(event.clientX,event.clientY),gx=Math.floor(point.x/TILE),gy=Math.floor(point.y/TILE);
        const type=getBlock(gx,gy);if(spikeTypes.includes(type))setBlock(gx,gy,rotateSpike(type));draw();return;
      }
      if(event.button!==0&&event.button!==2)return;
      event.preventDefault();paintingButton=event.button;lastPaintCell="";
      canvas.setPointerCapture(event.pointerId);paintAtPointer();
    });
    canvas.addEventListener("pointermove",event=>{lastPointer={x:event.clientX,y:event.clientY};paintAtPointer();});
    function stopPainting(event){
      if(event.pointerId!==undefined&&canvas.hasPointerCapture(event.pointerId))canvas.releasePointerCapture(event.pointerId);
      paintingButton=null;lastPaintCell="";
    }
    canvas.addEventListener("pointerup",stopPainting);
    canvas.addEventListener("pointercancel",stopPainting);
    canvas.addEventListener("contextmenu",event=>event.preventDefault());
    document.querySelector("#modeButton").addEventListener("click",()=>mode==="editor"?startGame():toEditor());
    document.querySelector("#saveButton").addEventListener("click",saveLevel);
    document.querySelector("#loadButton").addEventListener("click",loadLevel);
    document.querySelector("#restartButton").addEventListener("click",restart);
    document.querySelector("#touchJump").addEventListener("pointerdown",event=>{event.preventDefault();spaceHeld=true;jumpRequested=true;});
    document.querySelector("#touchJump").addEventListener("pointerup",()=>spaceHeld=false);
    document.querySelector("#touchJump").addEventListener("pointercancel",()=>spaceHeld=false);
    addEventListener("keydown",event=>{
      const code=event.code;keys.add(code);
      if(code==="KeyS"&&(event.ctrlKey||event.metaKey)){event.preventDefault();saveLevel();return;}
      if(mode==="editor"){
        const shortcuts={Digit1:1,Digit2:2,Digit3:3,Digit4:4,Digit5:5,Digit6:6,Digit7:7,Digit8:8,Digit9:9,Digit0:10,KeyQ:13,KeyE:15};
        const directions={KeyW:"w",KeyA:"a",KeyS:"s",KeyD:"d"};
        if(directions[code])orientSpike(directions[code]);
        else if(shortcuts[code]!==undefined)selectTool(shortcuts[code]);
        if(code==="KeyR"&&spikeTypes.includes(selected))selectTool(rotateSpike(selected));
      }else if(mode==="play"){
        if(code==="Space"){event.preventDefault();spaceHeld=true;jumpRequested=true;}
        else if(code==="KeyR")restart();
        else if(code==="Escape")toEditor();
      }
    });
    addEventListener("keyup",event=>{keys.delete(event.code);if(event.code==="Space")spaceHeld=false;});
    addEventListener("blur",()=>{keys.clear();spaceHeld=false;paintingButton=null;lastPaintCell="";});
    addEventListener("resize",resize);selectTool(SPIKE);resize();requestAnimationFrame(frame);
    if("serviceWorker" in navigator)navigator.serviceWorker.register("/service-worker.js").catch(error=>console.error("Не удалось зарегистрировать service worker:",error));
  </script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    def send_body(self, body, content_type, cache_control="no-cache", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        if urlsplit(self.path).path == "/service-worker.js":
            self.send_header("Service-Worker-Allowed", "/")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            self.send_body(b"ok", "text/plain; charset=utf-8", "no-store")
            return
        if path in PWA_ASSETS:
            body, content_type = PWA_ASSETS[path]
            self.send_body(body, content_type)
            return
        if path == "/api/best":
            with BEST_LOCK:
                best = read_best_score()
            self.send_body(
                json.dumps({"best": best}).encode("utf-8"),
                "application/json; charset=utf-8",
                "no-store",
            )
            return
        pages = {
            "/": LAUNCHER_PAGE,
            "/index.html": LAUNCHER_PAGE,
            "/classic": CLASSIC_PAGE,
            "/arena": ARENA_PAGE,
            "/grid": GRID_PAGE,
        }
        page = pages.get(path)
        if page is not None:
            self.send_body(page.encode("utf-8"), "text/html; charset=utf-8")
            return
        self.send_error(404)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/api/arena":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 32768:
                    self.send_error(413)
                    return
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(data, dict):
                    self.send_error(400)
                    return
                snapshot = sync_arena_player(data)
                self.send_body(
                    json.dumps(snapshot, separators=(",", ":")).encode("utf-8"),
                    "application/json; charset=utf-8",
                    "no-store",
                )
            except (ValueError, TypeError, json.JSONDecodeError):
                self.send_error(400)
            return
        if path != "/api/best":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 1024:
                self.send_error(413)
                return
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(data, dict):
                self.send_error(400)
                return
            score = data.get("score")
            if isinstance(score, bool) or not isinstance(score, int) or score < 0:
                self.send_error(400)
                return
            best = update_best_score(score)
            self.send_body(
                json.dumps({"best": best}).encode("utf-8"),
                "application/json; charset=utf-8",
                "no-store",
            )
        except (ValueError, TypeError, json.JSONDecodeError):
            self.send_error(400)

    def do_HEAD(self):
        self.do_GET()

    def log_message(self, format, *args):
        return


def local_ip():
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def main():
    with ThreadingHTTPServer((HOST, PORT), Handler) as server:
        if bool(TLS_CERT_FILE) != bool(TLS_KEY_FILE):
            raise RuntimeError("Укажите оба значения SNAKE_TLS_CERT и SNAKE_TLS_KEY для HTTPS.")
        scheme = "http"
        if TLS_CERT_FILE and TLS_KEY_FILE:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(TLS_CERT_FILE, TLS_KEY_FILE)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            scheme = "https"

        address = local_ip()
        print(f"Games запущено локально: {scheme}://127.0.0.1:{PORT}")
        print(f"В локальной сети: {scheme}://{address}:{PORT}")
        if scheme == "http":
            print("Для установки на Samsung нужен доверенный HTTPS-сертификат (SNAKE_TLS_CERT и SNAKE_TLS_KEY).")
        if not os.environ.get("PORT"):
            webbrowser.open(f"{scheme}://127.0.0.1:{PORT}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nСервер остановлен.")


if __name__ == "__main__":
    main()
