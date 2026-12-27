import argparse
from datetime import datetime
import io
import json
import math
import os
import random
import shutil
import sys
import tempfile
import time
import wave

try:
    from opensimplex import OpenSimplex
    HAS_SIMPLEX = True
except ImportError:
    OpenSimplex = None
    HAS_SIMPLEX = False

if os.name == "nt":
    import msvcrt
    import winsound
else:
    import select
    import termios
    import tty
    winsound = None

RESET = "\033[0m"
STATE_FILE = "bivouac_state.json"

# Progression claire de densité pour le rendu --mono
RAMP_CLOUD = " .,-"     # Nuages et halo lunaire très légers
RAMP_FAR = "  ..,"      # Très aérien, presque brumeux
RAMP_MID = " .,:;-"     # Relief intermédiaire doux
RAMP_NEAR = " :=+#"     # Premier plan dense et rocailleux
RAMP_SNOW = ".*^"       # Sommets enneigés plus lisibles, moins chargés
RAMP_SOFT = " .,:;-~=+*#%@"
RAMP_WATER = "  ._~-~="
RAMP_FIRE = " .'`^,:;-=+*#%@&"

# Seuil relevé pour limiter les traits directionnels parasites dans les versants
EDGE_THRESHOLD = 0.34


def enable_ansi_on_windows() -> None:
    if os.name == "nt":
        os.system("")


def get_canvas_size() -> tuple[int, int]:
    term = shutil.get_terminal_size((120, 34))
    return max(64, term.columns), max(20, term.lines - 2)


def clamp(v: float, lo: float = 0.0, hi: float = 255.0) -> int:
    return int(lo if v < lo else (hi if v > hi else v))


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return (
        clamp(lerp(c1[0], c2[0], t)),
        clamp(lerp(c1[1], c2[1], t)),
        clamp(lerp(c1[2], c2[2], t)),
    )


def add_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> tuple[int, int, int]:
    return (clamp(c1[0] + c2[0]), clamp(c1[1] + c2[1]), clamp(c1[2] + c2[2]))


def lum(c: tuple[int, int, int]) -> float:
    """Luminance perceptuelle normalisée entre 0.0 et 1.0."""
    return (0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]) / 255.0


def get_cycle_palette(
    phase: float,
) -> tuple[str, float, tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    """
    phase in [0.0, 1.0] :
      0.00 -> Crépuscule
      0.35 -> Nuit profonde
      0.75 -> Aube
      1.00 -> Retour crépuscule
    Retourne (nom_phase, visibilite_etoiles, sky_tint, mtn_far, mtn_mid, mtn_near).
    """
    if phase < 0.25:
        t = phase / 0.25
        name = "Crépuscule"
        stars_vis = t
        sky = lerp_rgb((115, 72, 68), (24, 34, 52), t)
        far = lerp_rgb((92, 68, 78), (60, 76, 102), t)
        mid = lerp_rgb((66, 52, 64), (46, 60, 82), t)
        near = lerp_rgb((42, 38, 48), (34, 46, 62), t)
    elif phase < 0.65:
        name = "Nuit"
        stars_vis = 1.0
        sky = (24, 34, 52)
        far = (60, 76, 102)
        mid = (46, 60, 82)
        near = (34, 46, 62)
    elif phase < 0.88:
        t = (phase - 0.65) / 0.23
        name = "Aube"
        stars_vis = 1.0 - t
        sky = lerp_rgb((24, 34, 52), (145, 105, 88), t)
        far = lerp_rgb((60, 76, 102), (118, 92, 95), t)
        mid = lerp_rgb((46, 60, 82), (82, 68, 78), t)
        near = lerp_rgb((34, 46, 62), (52, 48, 56), t)
    else:
        t = (phase - 0.88) / 0.12
        name = "Aube"
        stars_vis = 0.0
        sky = lerp_rgb((145, 105, 88), (115, 72, 68), t)
        far = lerp_rgb((118, 92, 95), (92, 68, 78), t)
        mid = lerp_rgb((82, 68, 78), (66, 52, 64), t)
        near = lerp_rgb((52, 48, 56), (42, 38, 48), t)

    return name, stars_vis, sky, far, mid, near


def pick_char(value: float, ramp: str = RAMP_SOFT) -> str:
    idx = int(max(0.0, min(1.0, value)) * (len(ramp) - 1))
    return ramp[idx]


def pick_edge_char(gx: float, gy: float) -> str:
    """Choisit |, /, \\, - ou _ selon l'angle du gradient local."""
    angle = math.degrees(math.atan2(gy, gx)) % 180.0
    if angle < 22.5 or angle >= 157.5:
        return "|"
    if 22.5 <= angle < 67.5:
        return "/"
    if 67.5 <= angle < 112.5:
        return "-" if gy < 0 else "_"
    return "\\"


class NonBlockingInput:
    def __init__(self) -> None:
        self.old_settings = None

    def __enter__(self) -> "NonBlockingInput":
        if os.name != "nt" and sys.stdin.isatty():
            self.old_settings = termios.tcgetattr(sys.stdin)
            tty.setcbreak(sys.stdin.fileno())
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if os.name != "nt" and self.old_settings is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self.old_settings)

    def read_key(self) -> str | None:
        if os.name == "nt":
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0") and msvcrt.kbhit():
                    msvcrt.getwch()
                    return None
                return ch
            return None
        if sys.stdin.isatty():
            dr, _, _ = select.select([sys.stdin], [], [], 0)
            if dr:
                return sys.stdin.read(1)
        return None


def _build_wav_bytes(samples: list[float], sample_rate: int = 11025) -> bytes:
    """Encode une liste d'échantillons [-1.0, 1.0] en WAV PCM 16 bits en mémoire."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        pcm = bytearray()
        for s in samples:
            val = max(-32767, min(32767, int(s * 32767)))
            pcm.extend(val.to_bytes(2, byteorder="little", signed=True))
        wf.writeframes(bytes(pcm))
    return buf.getvalue()


class AmbientAudio:
    """Ambiance sonore procédurale légère (Windows : winsound via fichiers temp, ailleurs : silencieux)."""

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = bool(enabled and winsound is not None)
        self.current_mode = ""
        self._last_crackle = 0.0
        self._files: dict[str, str] = {}
        if winsound is not None:
            self._prepare_buffers()

    def _prepare_buffers(self) -> None:
        sr = 11025
        n = sr * 2  # Boucle de 2 s
        tmp_dir = tempfile.gettempdir()

        def write_tmp(name: str, data: bytes) -> str:
            path = os.path.join(tmp_dir, f"bivouac_audio_{name}.wav")
            try:
                with open(path, "wb") as f:
                    f.write(data)
            except OSError:
                return ""
            return path

        # Pluie : bruit filtré doux
        rain: list[float] = []
        acc = 0.0
        for _ in range(n):
            acc = acc * 0.72 + random.uniform(-1.0, 1.0) * 0.28
            rain.append(acc * 0.22)
        self._files["Pluie"] = write_tmp("rain", _build_wav_bytes(rain, sr))

        # Vent / Neige : bruit grave et feutré
        wind_buf: list[float] = []
        acc = 0.0
        for i in range(n):
            mod = 0.6 + 0.4 * math.sin(2.0 * math.pi * i / n)
            acc = acc * 0.94 + random.uniform(-1.0, 1.0) * 0.06
            wind_buf.append(acc * 0.26 * mod)
        wind_path = write_tmp("wind", _build_wav_bytes(wind_buf, sr))
        self._files["Neige"] = wind_path
        self._files["Couvert"] = wind_path

        # Crépitement : impulsion sèche et courte
        crackle: list[float] = []
        cn = int(sr * 0.06)
        for i in range(cn):
            env = (1.0 - i / cn) ** 3
            crackle.append(random.uniform(-1.0, 1.0) * env * 0.28)
        self._files["crackle"] = write_tmp("crackle", _build_wav_bytes(crackle, sr))

    def update(self, weather: str, fire_energy: float, wind: float) -> None:
        if not self.enabled or winsound is None:
            return
        target = weather if weather in ("Pluie", "Neige") else ("Couvert" if abs(wind) > 0.2 else "")
        now = time.perf_counter()

        # Priorité à la boucle météo (pluie ou souffle de vent)
        if target != self.current_mode:
            self.current_mode = target
            path = self._files.get(target, "")
            if path and os.path.exists(path):
                winsound.PlaySound(
                    path,
                    winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP,
                )
            else:
                winsound.PlaySound(None, 0)

        # Petit crépitement ponctuel par temps sec quand le feu est actif
        if target == "" and fire_energy > 25.0 and (now - self._last_crackle) > random.uniform(1.8, 4.5):
            self._last_crackle = now
            path = self._files.get("crackle", "")
            if path and os.path.exists(path):
                winsound.PlaySound(
                    path,
                    winsound.SND_FILENAME | winsound.SND_ASYNC,
                )

    def stop(self) -> None:
        if winsound is not None:
            self.current_mode = ""
            winsound.PlaySound(None, 0)


def ridge_height(
    x: int,
    simplex,
    layer_offset: float,
    base: float,
    amp: float,
    sharpness: float = 2.0,
) -> int:
    """Profil de montagne alpin acéré (ridged multifractal) avec repli sinusoïdal."""
    if HAS_SIMPLEX and simplex is not None:
        def ridged(freq: float, y_off: float) -> float:
            r = 1.0 - abs(simplex.noise2(x * freq, y_off))
            return r ** sharpness

        n = (
            ridged(0.036, layer_offset) * 0.58
            + ridged(0.078, layer_offset + 11.3) * 0.28
            + ridged(0.165, layer_offset + 27.1) * 0.14
        )
        centered = (n - 0.45) * 1.85
        return int(base - centered * amp)

    # Repli sans dépendance si opensimplex n'est pas installé
    n = (
        math.sin(x * 0.055 + layer_offset) * 0.50
        + math.sin(x * 0.13 + layer_offset * 2.1) * 0.28
        + math.sin(x * 0.27 + layer_offset * 0.7) * 0.14
        + math.cos(x * 0.43 + layer_offset * 1.4) * 0.08
    )
    return int(base + n * amp)


def build_pines(w: int, fire_x: int, tent_x: int, seed: int) -> list[int]:
    """Génère des silhouettes de sapins aérées en laissant une large clairière au centre."""
    heights = [0] * w
    x = 2
    rng = random.Random(seed)
    while x < w - 3:
        if abs(x - fire_x) < 13 or abs(x - tent_x) < 9:
            x += 1
            continue
        if rng.random() < 0.24:
            tree_h = rng.randint(4, 7)
            half_w = max(2, tree_h // 2)
            for dx in range(-half_w, half_w + 1):
                px = x + dx
                if 0 <= px < w and abs(px - fire_x) >= 10 and abs(px - tent_x) >= 7:
                    ratio = 1.0 - abs(dx) / (half_w + 0.7)
                    col_h = int(tree_h * ratio) + ((dx + tree_h) % 2)
                    heights[px] = max(heights[px], col_h)
            x += rng.randint(5, 9)
        else:
            x += 1
    return heights


def render_ascii(
    chars: list[list[str]],
    colors: list[list[tuple[int, int, int]]],
    hud: str,
    w: int,
    prev_lines: list[str] | None = None,
    mono: bool = False,
) -> list[str]:
    """Rend uniquement les lignes modifiées grâce à un tampon différentiel ANSI."""
    lines: list[str] = []
    if mono:
        for row_c in chars:
            lines.append("".join(row_c))
        lines.append(hud[:w].ljust(w))
    else:
        for y in range(len(chars)):
            row_c = chars[y]
            row_rgb = colors[y]
            parts = []
            last_fg = None
            for x in range(w):
                ch = row_c[x]
                if ch == " ":
                    parts.append(" ")
                    continue
                fg = row_rgb[x]
                if fg != last_fg:
                    parts.append(f"\033[38;2;{fg[0]};{fg[1]};{fg[2]}m")
                    last_fg = fg
                parts.append(ch)
            parts.append(RESET)
            lines.append("".join(parts))
        lines.append(f"\033[38;2;115;125;140m{hud[:w].ljust(w)}{RESET}")

    out: list[str] = []
    if prev_lines is None or len(prev_lines) != len(lines):
        # Premier affichage ou après redimensionnement : réécriture complète
        out.append("\033[H")
        out.append("\n".join(lines))
    else:
        # Mode différentiel : on ne touche qu'aux lignes dont le rendu ANSI a changé
        for y, line in enumerate(lines):
            if line != prev_lines[y]:
                out.append(f"\033[{y + 1};1H{line}")

    if out:
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    return lines


def save_state(
    seed: int,
    fire_energy: float,
    weather: str,
    cloud_cover: float,
    cycle_phase: float,
    snow_cover: float,
    temp_c: float,
    cycle_paused: bool,
) -> None:
    data = {
        "seed": seed,
        "fire_energy": round(fire_energy, 2),
        "weather": weather,
        "cloud_cover": round(cloud_cover, 3),
        "cycle_phase": round(cycle_phase, 4),
        "snow_cover": round(snow_cover, 3),
        "temp_c": round(temp_c, 2),
        "cycle_paused": bool(cycle_paused),
        "timestamp": time.time(),
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def load_state() -> dict | None:
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def format_duration(seconds: float) -> str:
    """Formate une durée écoulée en s, min ou h min pour le HUD."""
    total = int(seconds)
    if total < 60:
        return f"{total} s"
    minutes, _ = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours} h {rem_m:02d}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Le Bivouac — rendu ASCII directionnel artistique")
    parser.add_argument("--mono", action="store_true", help="Mode noir et blanc pur (sans TrueColor)")
    parser.add_argument("--seed", type=int, default=None, help="Graine pour recharger un paysage précis")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="Supprime bivouac_state.json et repart avec un nouveau bivouac",
    )
    parser.add_argument(
        "--winter",
        action="store_true",
        help="Force le mode hiver (température négative, neige au lieu de la pluie)",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=11.0,
        help="Vitesse d'animation en images par seconde (défaut : 11.0, bornée entre 1 et 30)",
    )
    parser.add_argument(
        "--sound",
        action="store_true",
        help="Active l'ambiance sonore procédurale discrète (Windows uniquement, désactivé par défaut)",
    )
    args = parser.parse_args()

    mono_mode: bool = args.mono
    fps = max(1.0, min(30.0, args.fps))
    frame_duration = 1.0 / fps
    save_every = max(10, int(fps * 5))

    if args.reset and os.path.exists(STATE_FILE):
        try:
            os.remove(STATE_FILE)
        except OSError:
            pass

    notice = ""
    notice_timer = 0.0

    saved = None if args.reset else load_state()
    if saved and args.seed is None:
        current_seed = int(saved.get("seed", random.randint(1000, 999999)))
        fire_energy = float(saved.get("fire_energy", 95.0))
        weather = str(saved.get("weather", "Nuit claire"))
        cloud_cover = float(saved.get("cloud_cover", 0.15))
        cycle_phase = float(saved.get("cycle_phase", 0.15))
        snow_cover = float(saved.get("snow_cover", 0.35 if args.winter else 0.0))
        temp_c = float(saved.get("temp_c", -4.0 if args.winter else 4.0))
        cycle_paused = bool(saved.get("cycle_paused", False))

        elapsed = max(0.0, time.time() - float(saved.get("timestamp", time.time())))
        decay_per_sec = 0.05 if weather == "Pluie" else (0.02 if weather == "Neige" else 0.015)
        fire_energy = max(0.0, fire_energy - elapsed * decay_per_sec)

        if not cycle_paused:
            cycle_phase = (cycle_phase + elapsed / 900.0) % 1.0

        if weather == "Neige":
            snow_cover = min(1.0, snow_cover + elapsed * 0.002)
        elif temp_c > 0.5 and not args.winter:
            snow_cover = max(0.0, snow_cover - elapsed * 0.0015)

        if args.winter:
            temp_c = min(temp_c, -1.0)
            snow_cover = max(snow_cover, 0.35)

        if elapsed >= 120:
            precip_label = "Neige" if (args.winter or temp_c <= 0.0) else "Pluie"
            weather = random.choice(["Nuit claire", "Couvert", precip_label])
            if weather == "Nuit claire":
                cloud_cover = random.uniform(0.05, 0.25)
            elif weather == "Couvert":
                cloud_cover = random.uniform(0.55, 0.80)
            else:
                cloud_cover = random.uniform(0.85, 1.0)

        if elapsed >= 5:
            notice = f"Absent {format_duration(elapsed)}"
            notice_timer = 35.0
    else:
        current_seed = args.seed if args.seed is not None else random.randint(1000, 999999)
        fire_energy = 95.0
        weather = "Nuit claire"
        cloud_cover = 0.15
        cycle_phase = 0.15
        snow_cover = 0.35 if args.winter else 0.0
        temp_c = -4.0 if args.winter else 4.0
        cycle_paused = False
        if args.reset:
            notice = "Nouveau bivouac"
            notice_timer = 22.0

    enable_ansi_on_windows()
    w, h = get_canvas_size()

    def generate_world(seed: int):
        rng = random.Random(seed)
        simplex = OpenSimplex(seed) if HAS_SIMPLEX else None

        s_y = rng.randint(int(h * 0.58), int(h * 0.74))
        f_x = rng.randint(int(w * 0.28), int(w * 0.72))
        f_y = s_y - 1

        tent_side = rng.choice([-1, 1])
        t_x = f_x + tent_side * rng.randint(8, 12)
        t_x = max(8, min(w - 9, t_x))

        s_pines = rng.randint(0, 99999)
        m_x = rng.randint(int(w * 0.15), int(w * 0.85))
        m_y = rng.randint(int(h * 0.09), int(s_y * 0.30))

        mtn_far = [ridge_height(x, simplex, 1.5, s_y * 0.55, s_y * 0.24, sharpness=2.4) for x in range(w)]
        mtn_mid = [ridge_height(x, simplex, 7.2, s_y * 0.70, s_y * 0.18, sharpness=2.0) for x in range(w)]
        mtn_near = [ridge_height(x, simplex, 14.8, s_y * 0.83, s_y * 0.14, sharpness=1.6) for x in range(w)]

        if HAS_SIMPLEX and simplex is not None:
            snow_far = [int(s_y * 0.44 + simplex.noise2(x * 0.08, 33.1) * 1.8) for x in range(w)]
            snow_mid = [int(s_y * 0.62 + simplex.noise2(x * 0.09, 41.7) * 1.4) for x in range(w)]
        else:
            snow_far = [int(s_y * 0.44 + math.sin(x * 0.18) * 1.5) for x in range(w)]
            snow_mid = [int(s_y * 0.62 + math.cos(x * 0.21) * 1.2) for x in range(w)]

        return (
            mtn_far,
            mtn_mid,
            mtn_near,
            snow_far,
            snow_mid,
            build_pines(w, f_x, t_x, s_pines),
            m_x,
            m_y,
            s_y,
            f_x,
            f_y,
            t_x,
        )

    (
        mtn_far,
        mtn_mid,
        mtn_near,
        snow_far,
        snow_mid,
        pines,
        moon_x,
        moon_y,
        shore_y,
        fire_x,
        fire_y,
        tent_x,
    ) = generate_world(current_seed)
    cloud_noise = OpenSimplex(current_seed + 101) if HAS_SIMPLEX else None

    def generate_stars(seed: int) -> list[tuple[int, int, float, float]]:
        rng = random.Random(seed + 7)
        return [
            (rng.randint(0, w - 1), rng.randint(0, int(h * 0.42)), rng.uniform(0.35, 1.0), rng.uniform(0, 6.28))
            for _ in range(int(w * 0.45))
        ]

    stars = generate_stars(current_seed)

    fire_w, fire_h = 11, 8
    heat = [[0.0] * fire_w for _ in range(fire_h)]

    cycle_speed_per_sec = 0.0132  # ≈ 0.0012 par frame à 11 FPS
    t_speed_per_sec = 1.54        # ≈ 0.14 par frame à 11 FPS
    sim_time = 0.0
    last_frame_time = time.perf_counter()

    wind = 0.0
    flash = 0.0
    lightning_bolt: list[tuple[int, int, str]] = []
    lightning_cd = 0.0

    embers: list[dict] = []
    smoke: list[dict] = []
    raindrops: list[dict] = []
    fireflies: list[dict] = []
    shooting_star: dict | None = None

    chars = [[" " for _ in range(w)] for _ in range(h)]
    prev_lines: list[str] | None = None
    tick = 0
    audio = AmbientAudio(enabled=args.sound)

    sys.stdout.write("\033[2J\033[?25l")
    sys.stdout.flush()

    try:
        with NonBlockingInput() as kb:
            while True:
                tick += 1
                now = time.perf_counter()
                dt = min(0.25, max(0.0, now - last_frame_time))
                last_frame_time = now
                frame_start = now
                step_scale = dt * 11.0  # 1.0 à 11 FPS

                # Détection du redimensionnement du terminal à chaud
                if tick % 4 == 0:
                    new_w, new_h = get_canvas_size()
                    if (new_w, new_h) != (w, h):
                        w, h = new_w, new_h
                        (
                            mtn_far,
                            mtn_mid,
                            mtn_near,
                            snow_far,
                            snow_mid,
                            pines,
                            moon_x,
                            moon_y,
                            shore_y,
                            fire_x,
                            fire_y,
                            tent_x,
                        ) = generate_world(current_seed)
                        stars = generate_stars(current_seed)
                        chars = [[" " for _ in range(w)] for _ in range(h)]
                        prev_lines = None
                        embers = [e for e in embers if 0 <= e["x"] < w and 0 <= e["y"] < shore_y]
                        smoke = [s for s in smoke if 0 <= s["x"] < w and 0 <= s["y"] < shore_y]
                        raindrops = [d for d in raindrops if 0 <= d["x"] < w and 0 <= d["y"] < shore_y]
                        fireflies = [ff for ff in fireflies if 0 <= ff["x"] < w and 0 <= ff["y"] < shore_y]
                        shooting_star = None
                        sys.stdout.write("\033[2J")
                        sys.stdout.flush()
                        notice = f"Taille : {w}x{h}"
                        notice_timer = 14.0

                sim_time += dt
                t = sim_time * t_speed_per_sec
                flicker = math.sin(t * 2.7) * 0.08 + random.uniform(-0.04, 0.04)

                if not cycle_paused:
                    cycle_phase = (cycle_phase + cycle_speed_per_sec * dt) % 1.0

                phase_name, stars_vis, sky_tint, col_far, col_mid, col_near = get_cycle_palette(cycle_phase)
                moon_col = lerp_rgb((215, 195, 185), (238, 240, 224), stars_vis)
                water_surface_tint = lerp_rgb(sky_tint, (38, 60, 92), 0.35 + stars_vis * 0.45)
                water_deep_tint = lerp_rgb(col_near, (18, 28, 48), 0.55)

                # Température ambiante simulée selon le cycle lumineux
                base_temp = -4.0 if args.winter else 4.0
                temp_c = base_temp - stars_vis * 4.5 + math.sin(t * 0.05) * 0.8
                is_snowing_mode = args.winter or temp_c <= 0.0

                # Entrée clavier
                key = kb.read_key()
                if key == " ":
                    fire_energy = min(100.0, fire_energy + 25.0)
                    for _ in range(10):
                        embers.append({
                            "x": fire_x + random.uniform(-2.5, 2.5),
                            "y": float(fire_y - 1),
                            "vx": random.uniform(-0.35, 0.35),
                            "vy": random.uniform(-0.8, -0.35),
                            "life": float(random.randint(10, 20)),
                        })
                elif key in ("r", "R"):
                    current_seed = random.randint(1000, 999999)
                    (
                        mtn_far,
                        mtn_mid,
                        mtn_near,
                        snow_far,
                        snow_mid,
                        pines,
                        moon_x,
                        moon_y,
                        shore_y,
                        fire_x,
                        fire_y,
                        tent_x,
                    ) = generate_world(current_seed)
                    cloud_noise = OpenSimplex(current_seed + 101) if HAS_SIMPLEX else None
                    stars = generate_stars(current_seed)
                    embers.clear()
                    smoke.clear()
                    raindrops.clear()
                    fireflies.clear()
                    shooting_star = None
                    heat = [[0.0] * fire_w for _ in range(fire_h)]
                    save_state(
                        current_seed, fire_energy, weather, cloud_cover, cycle_phase, snow_cover, temp_c, cycle_paused
                    )
                    notice = f"Seed #{current_seed}"
                    notice_timer = 14.0
                elif key in ("t", "T"):
                    if cycle_phase < 0.25:
                        cycle_phase = 0.40
                        notice = "Phase : Nuit"
                    elif cycle_phase < 0.65:
                        cycle_phase = 0.80
                        notice = "Phase : Aube"
                    else:
                        cycle_phase = 0.05
                        notice = "Phase : Crépuscule"
                    save_state(
                        current_seed, fire_energy, weather, cloud_cover, cycle_phase, snow_cover, temp_c, cycle_paused
                    )
                    notice_timer = 14.0
                elif key in ("p", "P"):
                    cycle_paused = not cycle_paused
                    save_state(
                        current_seed, fire_energy, weather, cloud_cover, cycle_phase, snow_cover, temp_c, cycle_paused
                    )
                    notice = "Cycle en pause" if cycle_paused else "Cycle repris"
                    notice_timer = 14.0
                elif key in ("w", "W"):
                    if weather == "Nuit claire":
                        weather = "Couvert"
                        cloud_cover = max(cloud_cover, 0.65)
                        notice = "Météo : Couvert"
                    elif weather == "Couvert":
                        weather = "Neige" if is_snowing_mode else "Pluie"
                        cloud_cover = 0.92
                        notice = f"Météo : {weather}"
                    else:
                        weather = "Nuit claire"
                        cloud_cover = 0.10
                        raindrops.clear()
                        flash = 0.0
                        notice = "Météo : Nuit claire"
                    save_state(
                        current_seed, fire_energy, weather, cloud_cover, cycle_phase, snow_cover, temp_c, cycle_paused
                    )
                    notice_timer = 14.0
                elif key in ("m", "M"):
                    if winsound is None:
                        notice = "Audio indispo sur cet OS"
                    else:
                        audio.enabled = not audio.enabled
                        if not audio.enabled:
                            audio.stop()
                        notice = "Son : ON" if audio.enabled else "Son : OFF"
                    notice_timer = 14.0
                elif key in ("s", "S"):
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    fname = f"bivouac_{current_seed}_{stamp}.txt"
                    with open(fname, "w", encoding="utf-8") as f:
                        for row_c in chars:
                            f.write("".join(row_c) + "\n")
                    notice = f"Sauvé : {fname}"
                    notice_timer = 18.0

                # Sauvegarde périodique (~5 s)
                if tick % save_every == 0:
                    save_state(
                        current_seed, fire_energy, weather, cloud_cover, cycle_phase, snow_cover, temp_c, cycle_paused
                    )

                # Vent & Météo
                if tick % max(10, int(fps * 4)) == 0 and random.random() < 0.45:
                    wind = random.choice([-0.4, 0.0, 0.4])

                if weather == "Nuit claire":
                    cloud_cover = max(0.0, cloud_cover - 0.004 * step_scale)
                    if random.random() < 0.005 * step_scale:
                        weather = "Couvert"
                elif weather == "Couvert":
                    cloud_cover = min(1.0, cloud_cover + 0.012 * step_scale)
                    if cloud_cover >= 0.85:
                        weather = "Neige" if is_snowing_mode else "Pluie"
                else:
                    if random.random() < 0.009 * step_scale:
                        weather = "Nuit claire"

                precip_active = weather in ("Pluie", "Neige")
                if precip_active:
                    weather = "Neige" if is_snowing_mode else "Pluie"
                raining = weather == "Pluie"
                snowing = weather == "Neige"

                audio.update(weather, fire_energy, wind)

                # Accumulation / fonte progressive de la neige sur la tente et les sapins
                if snowing:
                    snow_cover = min(1.0, snow_cover + 0.0025 * step_scale)
                elif temp_c > 0.5 and not args.winter:
                    snow_cover = max(0.0, snow_cover - 0.0018 * step_scale)

                # Éclairs (uniquement pendant les orages de pluie)
                if lightning_cd > 0.0:
                    lightning_cd = max(0.0, lightning_cd - step_scale)
                if raining and flash <= 0.01 and lightning_cd == 0.0 and random.random() < 0.025 * step_scale:
                    flash = 1.0
                    lightning_cd = float(random.randint(25, 60))
                    bx = random.randint(int(w * 0.15), int(w * 0.85))
                    lightning_bolt = []
                    for by in range(0, mtn_far[bx]):
                        step = random.choice([-1, 0, 1])
                        bch = "\\" if step == 1 else ("/" if step == -1 else "|")
                        lightning_bolt.append((bx, by, bch))
                        bx = max(1, min(w - 2, bx + step))
                else:
                    flash *= 0.45 ** step_scale

                # Étoile filante rare
                if (
                    shooting_star is None
                    and cloud_cover < 0.5
                    and stars_vis > 0.3
                    and random.random() < 0.006 * step_scale
                ):
                    direction = random.choice([-1, 1])
                    shooting_star = {
                        "x": random.uniform(w * 0.15, w * 0.85),
                        "y": random.uniform(1.0, max(2.0, h * 0.18)),
                        "vx": direction * random.uniform(1.6, 2.4),
                        "vy": random.uniform(0.4, 0.8),
                        "life": float(random.randint(6, 10)),
                    }
                elif shooting_star is not None:
                    shooting_star["x"] += shooting_star["vx"] * step_scale
                    shooting_star["y"] += shooting_star["vy"] * step_scale
                    shooting_star["life"] -= step_scale
                    if shooting_star["life"] <= 0.0 or not (0 <= shooting_star["x"] < w and 0 <= shooting_star["y"] < shore_y):
                        shooting_star = None

                # Feu (diffusion de chaleur)
                fire_decay = (0.08 + (0.28 if raining else (0.12 if snowing else 0.0))) * step_scale
                fire_energy = max(0.0, fire_energy - fire_decay)
                base_intensity = fire_energy / 100.0
                for fx in range(fire_w):
                    dist_center = abs(fx - fire_w // 2) / (fire_w / 2)
                    target = max(0.0, (1.0 - dist_center ** 1.6) * base_intensity * random.uniform(0.8, 1.15))
                    heat[fire_h - 1][fx] = target
                for fy in range(fire_h - 2, -1, -1):
                    for fx in range(fire_w):
                        src_x = max(
                            0,
                            min(
                                fire_w - 1,
                                fx + random.choice([-1, 0, 1]) - (1 if wind > 0.2 else (-1 if wind < -0.2 else 0)),
                            ),
                        )
                        heat[fy][fx] = max(0.0, heat[fy + 1][src_x] - random.uniform(0.09, 0.22))

                # Braises
                if fire_energy > 20 and random.random() < base_intensity * 0.55 * step_scale:
                    embers.append({
                        "x": fire_x + random.uniform(-2.0, 2.0),
                        "y": float(fire_y - 2),
                        "vx": wind * 0.6 + random.uniform(-0.15, 0.15),
                        "vy": random.uniform(-0.6, -0.25),
                        "life": float(random.randint(10, 22)),
                    })
                embers = [
                    {
                        **e,
                        "x": e["x"] + e["vx"] * step_scale,
                        "y": e["y"] + e["vy"] * step_scale,
                        "life": e["life"] - step_scale,
                    }
                    for e in embers
                    if e["life"] > 1.0 and 0 <= e["x"] < w and 0 <= e["y"] < shore_y
                ]

                # Fumée
                if fire_energy > 5 and random.random() < 0.42 * step_scale:
                    smoke.append({
                        "x": fire_x + random.uniform(-1.0, 1.0),
                        "y": float(fire_y - 3),
                        "vx": wind * 1.15 + random.uniform(-0.12, 0.12),
                        "vy": random.uniform(-0.45, -0.28),
                        "life": float(random.randint(14, 26)),
                        "max_life": 26.0,
                    })
                smoke = [
                    {
                        **s,
                        "x": s["x"] + (s["vx"] + math.sin(t + s["life"] * 0.5) * 0.08) * step_scale,
                        "y": s["y"] + s["vy"] * step_scale,
                        "life": s["life"] - step_scale,
                    }
                    for s in smoke
                    if s["life"] > 1.0 and 0 <= s["x"] < w and 0 <= s["y"] < shore_y
                ]

                # Lucioles : actives uniquement par temps doux, sec et plutôt sombre
                mild_night = temp_c > 1.5 and not precip_active and stars_vis > 0.25
                if mild_night and len(fireflies) < 8 and random.random() < 0.08 * step_scale:
                    fireflies.append({
                        "x": random.uniform(4.0, w - 5.0),
                        "y": random.uniform(max(2.0, shore_y - 8.0), shore_y - 1.5),
                        "vx": random.uniform(-0.18, 0.18),
                        "vy": random.uniform(-0.08, 0.08),
                        "phase": random.uniform(0.0, 6.28),
                        "life": float(random.randint(45, 95)),
                    })
                next_fireflies = []
                for ff in fireflies:
                    ff["life"] -= (1.0 if mild_night else 3.0) * step_scale
                    nx = ff["x"] + (ff["vx"] + math.sin(t * 0.9 + ff["phase"]) * 0.12 + wind * 0.15) * step_scale
                    ny = ff["y"] + (ff["vy"] + math.cos(t * 1.1 + ff["phase"]) * 0.06) * step_scale
                    if ff["life"] > 0.0 and 1 <= nx < w - 1 and 1 <= ny < shore_y - 1:
                        next_fireflies.append({**ff, "x": nx, "y": ny})
                fireflies = next_fireflies

                # Pluie ou Neige
                if precip_active:
                    spawn_rate = (max(2, w // 22) if raining else max(1, w // 28)) * step_scale
                    whole_spawns = int(spawn_rate)
                    if random.random() < (spawn_rate - whole_spawns):
                        whole_spawns += 1
                    for _ in range(whole_spawns):
                        raindrops.append({
                            "x": random.uniform(0, w - 1),
                            "y": 0.0,
                            "phase": random.uniform(0.0, 6.28),
                            "glyph": random.choice(["*", ".", "+"]),
                        })
                next_drops = []
                for d in raindrops:
                    if snowing:
                        nx = d["x"] + (wind * 0.9 + math.sin(t * 1.6 + d.get("phase", 0.0)) * 0.25) * step_scale
                        ny = d["y"] + random.uniform(0.28, 0.45) * step_scale
                    else:
                        nx = d["x"] + (wind * 1.8) * step_scale
                        ny = d["y"] + 1.4 * step_scale
                    if ny < shore_y and 0 <= nx < w:
                        next_drops.append({**d, "x": nx, "y": ny})
                raindrops = next_drops

                # --- PASSE 1 : Construction du tampon couleur + luminance + plan ---
                colors = [[(0, 0, 0) for _ in range(w)] for _ in range(h)]
                lum_buf = [[0.0 for _ in range(w)] for _ in range(h)]
                layer_buf = [[0 for _ in range(w)] for _ in range(h)]
                snow_buf = [[False for _ in range(w)] for _ in range(h)]
                sky_flash = (145, 165, 205)

                for y in range(shore_y):
                    for x in range(w):
                        col = (0, 0, 0)
                        val = 0.0
                        layer = 0
                        is_snow = False

                        # Distance elliptique à la lune (dégagement des nuages + halo)
                        mdx = (x - moon_x) * 0.6
                        mdy = (y - moon_y)
                        md = math.sqrt(mdx * mdx + mdy * mdy)

                        # Nuages organiques (dégagés dans un rayon propre autour de la lune)
                        if y < mtn_mid[x] and md > 5.5:
                            if HAS_SIMPLEX and cloud_noise is not None:
                                wind_shift = wind * t * 0.55 + t * 0.12
                                cn = (
                                    cloud_noise.noise3(x * 0.055 - wind_shift, y * 0.18, t * 0.08) * 0.65
                                    + cloud_noise.noise3(x * 0.12 - wind_shift * 1.4, y * 0.35, t * 0.14) * 0.35
                                )
                                thresh = 0.62 - cloud_cover * 1.05
                                if cn > thresh:
                                    density = min(1.0, (cn - thresh) * 1.65)
                                    val = density * 0.38
                                    cloud_base = lerp_rgb((65, 78, 102), sky_tint, 0.55)
                                    col = lerp_rgb(cloud_base, (185, 200, 225), flash * 0.75)
                            else:
                                cn = (
                                    math.sin(x * 0.09 - t * 0.35 + y * 0.35)
                                    + math.cos(x * 0.06 - t * 0.22 - y * 0.45)
                                ) * 0.5
                                thresh = 1.05 - cloud_cover * 1.4
                                if cn > thresh:
                                    density = min(1.0, (cn - thresh) * 1.35)
                                    val = density * 0.35
                                    cloud_base = lerp_rgb((65, 78, 102), sky_tint, 0.55)
                                    col = lerp_rgb(cloud_base, (185, 200, 225), flash * 0.75)

                        # Halo lunaire discret
                        if val == 0.0 and 2.5 < md < 7.0 and cloud_cover < 0.8 and stars_vis > 0.15:
                            glow = ((1.0 - md / 7.0) ** 2.6) * (1.0 - cloud_cover * 0.75) * stars_vis
                            if glow > 0.18:
                                val = glow * 0.35
                                col = lerp_rgb(sky_tint, moon_col, 0.6)

                        # Plans de montagnes + sommets enneigés
                        if y >= mtn_near[x]:
                            val = 0.78
                            col = col_near
                            layer = 3
                        elif y >= mtn_mid[x]:
                            val = 0.50
                            col = col_mid
                            layer = 2
                            if y <= snow_mid[x] and (y - mtn_mid[x]) <= 3:
                                is_snow = True
                                snow_t = max(0.25, 1.0 - (y - mtn_mid[x]) / 3.5)
                                snow_col = lerp_rgb((210, 222, 238), sky_tint, 0.25)
                                col = lerp_rgb(col_mid, snow_col, snow_t)
                                val = min(1.0, val + 0.30 * snow_t)
                        elif y >= mtn_far[x]:
                            val = 0.26
                            col = col_far
                            layer = 1
                            if y <= snow_far[x] and (y - mtn_far[x]) <= 4:
                                is_snow = True
                                snow_t = max(0.30, 1.0 - (y - mtn_far[x]) / 4.5)
                                snow_col = lerp_rgb((225, 235, 248), sky_tint, 0.20)
                                col = lerp_rgb(col_far, snow_col, snow_t)
                                val = min(1.0, val + 0.35 * snow_t)

                        if layer in (1, 2, 3) and flash > 0.05:
                            col = lerp_rgb(col, sky_flash, flash * 0.6)
                            val = min(1.0, val + flash * 0.25)

                        # Sapins
                        if pines[x] > 0 and shore_y - pines[x] <= y < shore_y:
                            val = 0.92
                            col = lerp_rgb((38, 62, 54), col_near, 0.25)
                            layer = 4

                        # Éclairage dynamique du feu sur le paysage proche
                        if fire_energy > 0 and val > 0.0:
                            fdx = (x - fire_x) * 0.65
                            fdy = (y - fire_y) * 1.1
                            fd = math.sqrt(fdx * fdx + fdy * fdy)
                            rad = 10.0 + base_intensity * 16.0 + flicker * 3.0
                            if fd < rad:
                                light = ((1.0 - fd / rad) ** 1.8) * base_intensity
                                col = add_rgb(col, (int(205 * light), int(115 * light), int(35 * light)))
                                val = min(1.0, val + light * 0.35)

                        colors[y][x] = col
                        lum_buf[y][x] = val
                        layer_buf[y][x] = layer
                        snow_buf[y][x] = is_snow

                # --- PASSE 2 : Rendu ASCII directionnel + rampes par plan de profondeur ---
                chars = [[" " for _ in range(w)] for _ in range(h)]
                for y in range(shore_y):
                    for x in range(w):
                        val = lum_buf[y][x]
                        layer = layer_buf[y][x]
                        left = lum_buf[y][max(0, x - 1)]
                        right = lum_buf[y][min(w - 1, x + 1)]
                        up = lum_buf[max(0, y - 1)][x]
                        down = lum_buf[min(shore_y - 1, y + 1)][x]

                        gx = right - left
                        gy = down - up
                        mag = math.sqrt(gx * gx + gy * gy)

                        if mag >= EDGE_THRESHOLD and layer != 4 and not snow_buf[y][x]:
                            chars[y][x] = pick_edge_char(gx, gy)
                            if colors[y][x] == (0, 0, 0):
                                colors[y][x] = col_far
                        elif snow_buf[y][x]:
                            chars[y][x] = pick_char(0.35 + ((x + y) % 3) * 0.3, RAMP_SNOW)
                        elif layer == 1:
                            chars[y][x] = pick_char(0.25 + ((x + y * 2) % 4) * 0.18, RAMP_FAR)
                        elif layer == 2:
                            chars[y][x] = pick_char(0.30 + ((x * 2 + y) % 4) * 0.18, RAMP_MID)
                        elif layer == 3:
                            chars[y][x] = pick_char(0.38 + ((x + y * 3) % 4) * 0.20, RAMP_NEAR)
                        elif layer == 4:
                            rel_y = y - (shore_y - pines[x])
                            snow_depth = int(pines[x] * snow_cover * 0.65)
                            is_tree_snow = snow_cover > 0.12 and rel_y <= snow_depth

                            left_is_tree = x > 0 and layer_buf[y][x - 1] == 4
                            right_is_tree = x < w - 1 and layer_buf[y][x + 1] == 4

                            if rel_y == 0:
                                sway = math.sin(t * 2.2 + x * 0.7)
                                if wind > 0.15 or sway > 0.45:
                                    chars[y][x] = "/"
                                elif wind < -0.15 or sway < -0.45:
                                    chars[y][x] = "\\"
                                else:
                                    chars[y][x] = "^"
                            elif rel_y == pines[x] - 1:
                                chars[y][x] = "|" if (left_is_tree and right_is_tree) or pines[x] <= 4 else " "
                            elif not left_is_tree:
                                chars[y][x] = "/"
                            elif not right_is_tree:
                                chars[y][x] = "\\"
                            else:
                                chars[y][x] = " " if (x + y) % 2 == 0 else ("*" if is_tree_snow else "^")

                            if is_tree_snow and rel_y < pines[x] - 1:
                                snow_tint = lerp_rgb((220, 232, 246), sky_tint, 0.22)
                                snow_strength = min(1.0, snow_cover * (1.15 - rel_y / max(1, pines[x])))
                                colors[y][x] = lerp_rgb(colors[y][x], snow_tint, snow_strength)
                        elif layer == 0 and val > 0.05:
                            chars[y][x] = pick_char(val * 0.85, RAMP_CLOUD)

                # Détourage subtil en --mono : respiration autour de la silhouette des sapins
                if mono_mode:
                    for y in range(shore_y):
                        for x in range(1, w - 1):
                            if layer_buf[y][x] == 4:
                                for nx in (x - 1, x + 1):
                                    if layer_buf[y][nx] in (1, 2, 3) and not snow_buf[y][nx]:
                                        chars[y][nx] = " "

                # --- PASSE 3 : Surcouches ---
                if cloud_cover < 0.75 and stars_vis > 0.05:
                    for sx, sy, sb, sp in stars:
                        if sy < mtn_far[sx]:
                            tw = (math.sin(t * 2.0 + sp) * 0.35 + 0.65) * sb * (1.0 - cloud_cover) * stars_vis
                            if tw > 0.25:
                                chars[sy][sx] = "*" if tw > 0.72 else ("+" if tw > 0.48 else ".")
                                colors[sy][sx] = lerp_rgb((110, 125, 155), (235, 240, 255), tw)

                if shooting_star is not None:
                    head_x, head_y = shooting_star["x"], shooting_star["y"]
                    for k in range(4):
                        tx = int(head_x - k * (1 if shooting_star["vx"] > 0 else -1))
                        ty = int(head_y - k * 0.35)
                        if 0 <= tx < w and 0 <= ty < shore_y:
                            chars[ty][tx] = "*" if k == 0 else ("-" if k < 3 else ".")
                            colors[ty][tx] = (
                                (250, 248, 225) if k == 0 else lerp_rgb((220, 225, 245), (90, 105, 130), k / 3.0)
                            )

                # Lune plus ronde (ratio corrigé, contour doux)
                for dy in range(-2, 3):
                    for dx in range(-4, 5):
                        px, py = moon_x + dx, moon_y + dy
                        if 0 <= px < w and 0 <= py < shore_y:
                            d = math.sqrt((dx * 0.52) ** 2 + dy ** 2)
                            if d < 2.15:
                                chars[py][px] = "@" if d < 1.05 else ("O" if d < 1.65 else ".")
                                fade = max(cloud_cover * 0.75, (1.0 - stars_vis) * 0.45)
                                colors[py][px] = lerp_rgb(moon_col, sky_tint, fade)

                if flash > 0.35:
                    for bx, by, bch in lightning_bolt:
                        if 0 <= bx < w and 0 <= by < shore_y:
                            chars[by][bx] = bch
                            colors[by][bx] = (240, 248, 255)

                for s in smoke:
                    sx, sy = int(s["x"]), int(s["y"])
                    if 0 <= sx < w and 0 <= sy < shore_y and chars[sy][sx] in (" ", ".", ","):
                        ratio = s["life"] / s["max_life"]
                        chars[sy][sx] = random.choice(["(", ")"]) if ratio > 0.65 else ("~" if ratio > 0.3 else ".")
                        colors[sy][sx] = lerp_rgb((70, 78, 92), (145, 152, 165), ratio * 0.8)

                # Brume légère qui dérive juste au-dessus de la ligne d'eau
                if not raining:
                    mist_y = shore_y - 1
                    for x in range(w):
                        if abs(x - fire_x) < 6 or abs(x - tent_x) < 4:
                            continue
                        drift = x * 0.16 - t * (0.35 + abs(wind) * 0.6)
                        wave_v = math.sin(drift) * 0.6 + math.cos(drift * 0.55 + 1.4) * 0.4
                        if wave_v > 0.42 and chars[mist_y][x] == " ":
                            chars[mist_y][x] = "~" if wave_v > 0.72 else ("-" if wave_v > 0.56 else ".")
                            colors[mist_y][x] = lerp_rgb(sky_tint, (185, 200, 215), 0.45)

                tent_lines = [
                    "  /\\  ",
                    " /  \\ ",
                    "/____\\",
                ]

                # Détourage subtil de 1 case autour de la tente (actif en couleur et en --mono)
                for ty_off, tline in enumerate(tent_lines):
                    py = shore_y - 3 + ty_off
                    for tx_off, tch in enumerate(tline):
                        if tch == " ":
                            continue
                        px = tent_x - 3 + tx_off
                        for dy, dx in ((-1, 0), (0, -1), (0, 1)):
                            ny, nx = py + dy, px + dx
                            if 0 <= nx < w and 0 <= ny < shore_y:
                                if layer_buf[ny][nx] in (1, 2, 3) and not snow_buf[ny][nx]:
                                    chars[ny][nx] = " "

                fire_is_left = fire_x < tent_x
                for ty_off, tline in enumerate(tent_lines):
                    py = shore_y - 3 + ty_off
                    for tx_off, tch in enumerate(tline):
                        if tch == " ":
                            continue
                        px = tent_x - 3 + tx_off
                        if 0 <= px < w and 0 <= py < shore_y:
                            is_lit_side = (tx_off < 3) if fire_is_left else (tx_off >= 3)
                            lit_val = (0.35 + base_intensity * 0.65) if is_lit_side else 0.12
                            dark_tent = lerp_rgb((48, 56, 68), col_near, 0.35)
                            warm_tent = (225, 155, 78)
                            base_col = lerp_rgb(dark_tent, warm_tent, lit_val) if is_lit_side else dark_tent

                            if tch in ("/", "\\") and snow_cover > 0.10:
                                row_threshold = ty_off * 0.30
                                if snow_cover > row_threshold:
                                    local_snow = min(1.0, (snow_cover - row_threshold) / 0.35)
                                    snow_tint = lerp_rgb((226, 236, 248), sky_tint, 0.20)
                                    if is_lit_side and base_intensity > 0.2:
                                        snow_tint = lerp_rgb(snow_tint, (245, 200, 150), 0.35 * base_intensity)
                                    base_col = lerp_rgb(base_col, snow_tint, local_snow * 0.85)
                                    if ty_off == 0 and snow_cover > 0.55 and mono_mode:
                                        tch = "*"

                            chars[py][px] = tch
                            colors[py][px] = base_col

                # Détourage léger autour de la flamme pour la détacher du premier plan
                for fy in range(fire_h):
                    for fx in range(fire_w):
                        if heat[fy][fx] > 0.14:
                            px = fire_x - fire_w // 2 + fx
                            py = fire_y - fire_h + 1 + fy
                            for dy, dx in ((0, -1), (0, 1), (-1, 0)):
                                ny, nx = py + dy, px + dx
                                if 0 <= nx < w and 0 <= ny < shore_y and layer_buf[ny][nx] == 3:
                                    chars[ny][nx] = " "

                for fy in range(fire_h):
                    for fx in range(fire_w):
                        val = heat[fy][fx]
                        if val > 0.14:
                            px = fire_x - fire_w // 2 + fx
                            py = fire_y - fire_h + 1 + fy
                            if 0 <= px < w and 0 <= py < shore_y:
                                chars[py][px] = pick_char(val, RAMP_FIRE)
                                if val > 0.75:
                                    colors[py][px] = (255, 242, 180)
                                elif val > 0.45:
                                    colors[py][px] = lerp_rgb((245, 120, 20), (255, 220, 80), (val - 0.45) / 0.3)
                                else:
                                    colors[py][px] = lerp_rgb((150, 35, 10), (245, 120, 20), (val - 0.14) / 0.31)

                for e in embers:
                    ex, ey = int(e["x"]), int(e["y"])
                    if 0 <= ex < w and 0 <= ey < shore_y:
                        chars[ey][ex] = "*" if e["life"] > 10.0 else "."
                        colors[ey][ex] = (255, 210, 100) if e["life"] > 10.0 else (210, 75, 20)

                # Lucioles scintillantes
                for ff in fireflies:
                    fx, fy = int(ff["x"]), int(ff["y"])
                    pulse = math.sin(t * 2.4 + ff["phase"])
                    if 0 <= fx < w and 0 <= fy < shore_y and pulse > 0.15 and chars[fy][fx] == " ":
                        chars[fy][fx] = "*" if pulse > 0.72 else "."
                        colors[fy][fx] = (235, 245, 130) if pulse > 0.72 else (175, 205, 95)

                if snowing:
                    for d in raindrops:
                        rx, ry = int(d["x"]), int(d["y"])
                        if 0 <= rx < w and 0 <= ry < shore_y and chars[ry][rx] == " ":
                            chars[ry][rx] = d.get("glyph", "*")
                            colors[ry][rx] = (232, 238, 248)
                else:
                    drop_ch = "/" if wind < -0.15 else ("\\" if wind > 0.15 else "|")
                    for d in raindrops:
                        rx, ry = int(d["x"]), int(d["y"])
                        if 0 <= rx < w and 0 <= ry < shore_y:
                            chars[ry][rx] = drop_ch
                            colors[ry][rx] = (110, 145, 185) if flash < 0.3 else (220, 235, 255)

                # --- PASSE 4 : Lac synchronisé avec le cycle et les reflets ---
                for y in range(shore_y, h):
                    dist_shore = y - shore_y
                    if dist_shore == 0:
                        for x in range(w):
                            above_col = colors[shore_y - 1][x]
                            chars[y][x] = "_"
                            colors[y][x] = lerp_rgb((55, 65, 78), above_col, 0.4)
                        continue
                    ripple = math.sin(dist_shore * 1.15 - t * 2.2) * (0.9 + dist_shore * 0.14)
                    for x in range(w):
                        src_x = max(0, min(w - 1, int(x + ripple)))
                        src_y = max(0, min(shore_y - 1, shore_y - 1 - dist_shore))
                        src_ch = chars[src_y][src_x]
                        src_col = colors[src_y][src_x]
                        depth = min(1.0, dist_shore / max(1, h - shore_y))
                        water_base = lerp_rgb(water_surface_tint, water_deep_tint, depth)

                        near_fire_axis = abs(x - fire_x) <= 5 and base_intensity > 0.2
                        near_moon_axis = abs(x - moon_x) <= 3 and cloud_cover < 0.7 and stars_vis > 0.15

                        if near_fire_axis and math.sin(dist_shore * 1.7 + t * 3.1 + x) > 0.1:
                            chars[y][x] = pick_char(max(0.2, (1.0 - depth * 0.7) * base_intensity), RAMP_WATER)
                            colors[y][x] = lerp_rgb((245, 145, 45), water_base, 0.3 + depth * 0.5)
                        elif near_moon_axis and math.cos(dist_shore * 1.3 - t * 1.8 + x) > 0.25:
                            chars[y][x] = "~" if dist_shore % 2 == 0 else "-"
                            moon_reflect_col = lerp_rgb(sky_tint, moon_col, stars_vis)
                            colors[y][x] = lerp_rgb(moon_reflect_col, water_base, 0.35 + depth * 0.45)
                        elif src_ch != " ":
                            intensity = max(0.15, (1.0 - depth * 0.65) * lum(src_col))
                            chars[y][x] = pick_char(intensity, RAMP_WATER)
                            colors[y][x] = lerp_rgb(src_col, water_base, 0.38 + depth * 0.35)
                        elif random.random() < 0.03 * step_scale:
                            chars[y][x] = "~" if (x + dist_shore) % 2 == 0 else "-"
                            colors[y][x] = water_base

                if notice_timer > 0.0:
                    notice_timer = max(0.0, notice_timer - step_scale)
                else:
                    notice = ""
                pause_tag = " [II]" if cycle_paused else ""
                sound_tag = " [♪]" if audio.enabled else ""
                right_hud = (
                    f" | {notice}"
                    if notice
                    else " | Espace:Bois · t:Cycle · p:Pause · w:Météo · m:Son · r:Seed · s:Cap"
                )
                hud = (
                    f" Feu {int(fire_energy):3d}% | {temp_c:4.1f}°C | #{current_seed}"
                    f" | {phase_name}{pause_tag}{sound_tag} | {weather:<11}{right_hud}"
                )
                prev_lines = render_ascii(chars, colors, hud, w, prev_lines=prev_lines, mono=mono_mode)

                elapsed_frame = time.perf_counter() - frame_start
                sleep_time = frame_duration - elapsed_frame
                if sleep_time > 0.0:
                    time.sleep(sleep_time)

    except KeyboardInterrupt:
        audio.stop()
        save_state(current_seed, fire_energy, weather, cloud_cover, cycle_phase, snow_cover, temp_c, cycle_paused)
        sys.stdout.write(f"{RESET}\033[?25h\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()