import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tkinter import filedialog

import customtkinter as ctk
import minecraft_launcher_lib as mll
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageOps

DRIVE_API = "https://www.googleapis.com/drive/v3/files"
MC_SKINS_API = "https://api.minecraftservices.com/minecraft/profile/skins"

# Paleta
GOLD, GOLD_D = "#e0b84a", "#a8832a"
BAR, BAR_2 = "#0f0a18", "#1c1429"
PANEL, PANEL_2 = "#150f20", "#0e0a16"
CREAM, MUTED = "#f1e6c8", "#a89bb8"
PURPLE, PURPLE_H = "#2a1d3a", "#3d2a55"
TRACK, RED = "#3a2f4d", "#e5736d"
GREEN, GREEN_H, GREEN_D = "#3c8527", "#4aa032", "#2a5e1b"

# Geometría de la ventana
W, H, TOP, BOT = 1024, 600, 56, 92
CH = H - TOP - BOT          # alto de la escena central
SC = 10                     # escala del personaje (16x32 px -> 160x320)
CHAR_X, CHAR_FEET = 740, CH - 16


# ---------------------------------------------------------------- rutas y configuración
def app_dir() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent


def find_asset(rel: str) -> Path | None:
    for root in (app_dir(), Path(getattr(sys, "_MEIPASS", app_dir()))):
        p = root / "assets" / rel
        if p.exists():
            return p
    return None


def load_config() -> dict:
    for root in (app_dir(), Path(getattr(sys, "_MEIPASS", app_dir()))):
        p = root / "config.json"
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    raise FileNotFoundError("No se encontró config.json")


CFG = load_config()
APP_NAME = CFG.get("server_name", "CryztalCraft")
BASE = Path(os.getenv("APPDATA", Path.home())) / f".{CFG.get('folder_name', 'cryztalcraft')}"
BASE.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE = BASE / "settings.json"
SKIN_DIR = BASE / "skins"
CUSTOM_SKIN = SKIN_DIR / "current.png"
MPM_TEX_DIR = BASE / "moreplayermodels" / "assets" / "moreplayermodels" / "textures"


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(data: dict):
    SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- sincronización Drive
def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def drive_list(folder_id: str, key: str, prefix: str = "") -> list[dict]:
    out, token = [], None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed=false",
            "fields": "nextPageToken,files(id,name,mimeType,md5Checksum,size)",
            "pageSize": 1000,
            "key": key,
        }
        if token:
            params["pageToken"] = token
        r = requests.get(DRIVE_API, params=params, timeout=30)
        r.raise_for_status()
        data = r.json()
        for f in data["files"]:
            rel = f"{prefix}{f['name']}"
            if f["mimeType"] == "application/vnd.google-apps.folder":
                out += drive_list(f["id"], key, rel + "/")
            elif "md5Checksum" in f:
                out.append({"id": f["id"], "path": rel, "md5": f["md5Checksum"], "size": int(f["size"])})
        token = data.get("nextPageToken")
        if not token:
            return out


def sync_drive(status, progress):
    folder, key = CFG["drive_folder_id"], CFG["drive_api_key"]
    if not folder or not key or folder.startswith("PEGA_"):
        status("Drive no configurado, se omite la sincronización")
        return
    status("Buscando actualizaciones…")
    try:
        remote = drive_list(folder, key)
    except Exception as e:
        raise RuntimeError(f"No se pudo leer el Drive: {e}")

    todo = [f for f in remote if not (BASE / f["path"]).exists() or md5_file(BASE / f["path"]) != f["md5"]]

    remote_paths = {f["path"] for f in remote}
    for folder_name in CFG.get("strict_folders", ["mods"]):
        d = BASE / folder_name
        if d.exists():
            for p in d.rglob("*"):
                if p.is_file() and p.relative_to(BASE).as_posix() not in remote_paths:
                    status(f"Eliminando {p.name}")
                    p.unlink()

    total, done = sum(f["size"] for f in todo) or 1, 0
    for i, f in enumerate(todo, 1):
        status(f"Descargando {f['path']} ({i}/{len(todo)})")
        dest = BASE / f["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with requests.get(f"{DRIVE_API}/{f['id']}", params={"alt": "media", "key": key},
                          stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(tmp, "wb") as out:
                for chunk in r.iter_content(1 << 18):
                    out.write(chunk)
                    done += len(chunk)
                    progress(done / total)
        if md5_file(tmp) != f["md5"]:
            tmp.unlink()
            raise RuntimeError(f"Archivo corrupto: {f['path']}")
        tmp.replace(dest)
    progress(1)
    status("Mods al día" if todo else "Todo está actualizado")


# ---------------------------------------------------------------- Java / Forge
def ensure_java(status):
    rt = "java-runtime-gamma"  # Java 17
    if not (BASE / "runtime" / rt).exists():
        status("Instalando Java 17…")
        mll.runtime.install_jvm_runtime(rt, str(BASE))
    return mll.runtime.get_executable_path(rt, str(BASE))


def ensure_forge(java, status, progress):
    mc = CFG["minecraft_version"]
    fv = CFG.get("forge_version") or mll.forge.find_forge_version(mc)
    if "-" not in fv:
        fv = f"{mc}-{fv}"
    installed_id = mll.forge.forge_to_installed_version(fv)
    if installed_id in {v["id"] for v in mll.utils.get_installed_versions(str(BASE))}:
        return installed_id

    state = {"max": 1}
    cb = {
        "setStatus": lambda t: status(t),
        "setMax": lambda m: state.update(max=max(m, 1)),
        "setProgress": lambda p: progress(p / state["max"]),
    }
    status(f"Instalando Minecraft {mc}…")
    mll.install.install_minecraft_version(mc, str(BASE), callback=cb)
    status(f"Instalando Forge {fv}…")
    mll.forge.install_forge_version(fv, str(BASE), callback=cb, java=java)
    return installed_id


# ---------------------------------------------------------------- login Microsoft
OK_PAGE = ("<html><head><meta charset='utf-8'><title>CryztalCraft</title></head>"
           "<body style='background:#150f20;color:#e0b84a;font-family:Georgia,serif;text-align:center;"
           "padding-top:18vh'><h1>Sesión iniciada</h1><p style='color:#f1e6c8'>"
           "Ya puedes cerrar esta pestaña y volver al launcher.</p></body></html>")


class _Catcher(BaseHTTPRequestHandler):
    def do_GET(self):
        if "code=" in self.path or "error=" in self.path:
            self.server.result = self.path
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(OK_PAGE.encode())

    def log_message(self, *a):
        pass


def microsoft_login(client_id: str) -> dict:
    srv = HTTPServer(("localhost", 0), _Catcher)
    srv.result, srv.timeout = None, 1
    redirect = f"http://localhost:{srv.server_address[1]}"
    url, state, verifier = mll.microsoft_account.get_secure_login_data(client_id, redirect)
    webbrowser.open(url)
    deadline = time.time() + 180
    while srv.result is None and time.time() < deadline:
        srv.handle_request()
    srv.server_close()
    if srv.result is None:
        raise RuntimeError("Tiempo de espera agotado. Inténtalo de nuevo.")
    if "error=" in srv.result:
        raise RuntimeError("Inicio de sesión cancelado.")
    code = mll.microsoft_account.parse_auth_code_url(redirect + srv.result, state)
    return mll.microsoft_account.complete_login(client_id, None, redirect, code, verifier)


def microsoft_refresh(client_id: str, refresh_token: str) -> dict:
    return mll.microsoft_account.complete_refresh(client_id, None, "http://localhost", refresh_token)


def offline_uuid(name: str) -> str:
    h = bytearray(hashlib.md5(("OfflinePlayer:" + name).encode()).digest())
    h[6] = (h[6] & 0x0F) | 0x30
    h[8] = (h[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(h)))


def ms_icon() -> Image.Image:
    im = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for (x, y), c in {(2, 2): "#f25022", (21, 2): "#7fba00", (2, 21): "#00a4ef", (21, 21): "#ffb900"}.items():
        d.rectangle([x, y, x + 16, y + 16], fill=c)
    return im


# ---------------------------------------------------------------- skins: lectura y dibujo
def normalize_skin(img: Image.Image) -> Image.Image:
    """Acepta PNG 64x64 / 64x32 (y HD múltiplos) y devuelve RGBA en 64x64 o 64x32."""
    img = img.convert("RGBA")
    w, h = img.size
    if w % 64 == 0 and h in (w, w // 2):
        return img if w == 64 else img.resize((64, 64 if h == w else 32), Image.NEAREST)
    raise ValueError("La skin debe ser un PNG de 64×64 (o 64×32)")


def detect_slim(skin: Image.Image) -> bool:
    """Una skin 'slim' deja transparente la 4.ª columna del brazo derecho."""
    if skin.height != 64:
        return False
    col = skin.crop((47, 20, 48, 32)).getchannel("A")
    return col.getextrema() == (0, 0)


def render_front(skin: Image.Image, slim: bool) -> Image.Image:
    """Vista frontal del personaje (16x32 px) con capas externas."""
    legacy = skin.height == 32
    aw = 3 if slim else 4
    fig = Image.new("RGBA", (16, 32), (0, 0, 0, 0))

    def put(box, x, y, mirror=False):
        part = skin.crop(box)
        fig.alpha_composite(ImageOps.mirror(part) if mirror else part, (x, y))

    put((8, 8, 16, 16), 4, 0)                        # cabeza
    put((20, 20, 28, 32), 4, 8)                      # torso
    put((44, 20, 44 + aw, 32), 4 - aw, 8)            # brazo derecho
    put((4, 20, 8, 32), 4, 20)                       # pierna derecha
    if legacy:
        put((44, 20, 44 + aw, 32), 12, 8, mirror=True)
        put((4, 20, 8, 32), 8, 20, mirror=True)
    else:
        put((36, 52, 36 + aw, 64), 12, 8)            # brazo izquierdo
        put((20, 52, 24, 64), 8, 20)                 # pierna izquierda
        put((20, 36, 28, 48), 4, 8)                  # capas externas
        put((44, 36, 44 + aw, 48), 4 - aw, 8)
        put((52, 52, 52 + aw, 64), 12, 8)
        put((4, 36, 8, 48), 4, 20)
        put((4, 52, 8, 64), 8, 20)
    put((40, 8, 48, 16), 4, 0)                       # sombrero / pelo
    return fig


def compose_scene(base: Image.Image, skin, slim: bool) -> Image.Image:
    scene = base.convert("RGBA")
    if skin is None:
        return scene.convert("RGB")
    fig = render_front(skin, slim).resize((16 * SC, 32 * SC), Image.NEAREST)
    shadow = Image.new("RGBA", scene.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).ellipse(
        [CHAR_X - 95, CHAR_FEET - 12, CHAR_X + 95, CHAR_FEET + 12], fill=(0, 0, 0, 150))
    scene.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(7)))
    scene.alpha_composite(fig, (CHAR_X - fig.width // 2, CHAR_FEET - fig.height))
    return scene.convert("RGB")


def fetch_account_skin(ms: dict | None, name: str = "Steve"):
    """Devuelve (skin RGBA, es_slim) de la cuenta Microsoft (o una por defecto)."""
    url, slim = f"https://mc-heads.net/skin/{(ms or {}).get('id') or name}", False
    skins = (ms or {}).get("skins") or []
    act = next((s for s in skins if s.get("state") == "ACTIVE"), skins[0] if skins else None)
    if act:
        url, slim = act["url"], str(act.get("variant", "CLASSIC")).upper() == "SLIM"
    r = requests.get(url, timeout=10)
    r.raise_for_status()
    skin = normalize_skin(Image.open(io.BytesIO(r.content)))
    return skin, slim or detect_slim(skin)


# ---------------------------------------------------------------- interfaz
class Launcher(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.title(f"{APP_NAME} Launcher")
        self.geometry(f"{W}x{H}")
        self.resizable(False, False)
        self.configure(fg_color=BAR)

        for ttf in (app_dir() / "assets" / "fonts").glob("*.ttf"):
            ctk.FontManager.load_font(str(ttf))
        self.font = CFG.get("font", "Georgia")

        self.s = load_settings()
        self.ms, self.offline = None, False
        self.skin, self.slim = None, False
        self.base_scene = self.load_base_scene()
        self.views = {}

        self.build_scene()
        self.build_top()
        self.build_bottom()
        self.build_login_panel()
        self.build_home_panel()
        self.build_skin_panel()
        self.build_settings_panel()
        self.set_logged_in(False)
        self.after(150, self.try_restore_session)

    # ----- helpers
    def F(self, size, weight="normal", slant="roman"):
        return ctk.CTkFont(family=self.font, size=size, weight=weight, slant=slant)

    def panel(self, w, h):
        f = ctk.CTkFrame(self, width=w, height=h, fg_color=PANEL, border_color=GOLD_D, border_width=2,
                         corner_radius=2)
        f.pack_propagate(False)
        return f

    def gold_btn(self, parent, text, cmd, fg=PURPLE, hover=PURPLE_H, **kw):
        return ctk.CTkButton(parent, text=text, command=cmd, width=290, height=36, corner_radius=2, fg_color=fg,
                             hover_color=hover, border_color=GOLD_D, border_width=1, text_color=CREAM,
                             font=self.F(13, "bold"), **kw)

    def set_status(self, t, color=MUTED):
        self.after(0, lambda: self.status.configure(text=t, text_color=color))

    def set_progress(self, v):
        self.after(0, lambda: self.bar.set(min(max(v, 0), 1)))

    # ----- escena (fondo + personaje)
    def load_base_scene(self) -> Image.Image:
        path = find_asset("background.jpg") or find_asset("background.png")
        if path:
            return ImageOps.fit(Image.open(path).convert("RGB"), (W, CH), Image.LANCZOS, centering=(0.5, 0.4))
        return Image.new("RGB", (W, CH), "#1b1030")

    def build_scene(self):
        self.scene_img = ctk.CTkImage(self.base_scene, size=(W, CH))
        self.scene = ctk.CTkLabel(self, image=self.scene_img, text="")
        self.scene.place(x=0, y=TOP)

    def refresh_scene(self):
        img = compose_scene(self.base_scene, self.skin, self.slim)
        self.scene_img = ctk.CTkImage(img, size=(W, CH))
        self.scene.configure(image=self.scene_img)

    # ----- barra superior
    def build_top(self):
        self.top = ctk.CTkFrame(self, width=W, height=TOP, fg_color=BAR, corner_radius=0)
        self.top.place(x=0, y=0)
        ctk.CTkFrame(self.top, width=W, height=2, fg_color=GOLD_D, corner_radius=0).place(x=0, y=TOP - 2)
        ctk.CTkLabel(self.top, text="⚜  " + APP_NAME.upper(), font=self.F(20, "bold"),
                     text_color=GOLD).place(x=22, y=12)

        self.tabs, x = {}, 330
        for key, label in (("play", "JUGAR"), ("skin", "SKIN"), ("settings", "AJUSTES")):
            b = ctk.CTkButton(self.top, text=label, width=110, height=TOP - 6, corner_radius=0,
                              fg_color="transparent", hover_color=BAR_2, text_color=MUTED,
                              font=self.F(14, "bold"), command=lambda k=key: self.open_tab(k))
            b.place(x=x, y=0)
            self.tabs[key] = (b, x)
            x += 118
        self.underline = ctk.CTkFrame(self.top, width=110, height=3, fg_color=GOLD, corner_radius=0)

        self.chip = ctk.CTkFrame(self.top, fg_color="transparent")
        self.blank = ctk.CTkImage(Image.new("RGBA", (32, 32), (0, 0, 0, 0)), size=(32, 32))
        self.chip_avatar = ctk.CTkLabel(self.chip, text="", image=self.blank, width=32, height=32)
        self.chip_avatar.pack(side="left", padx=(0, 8))
        self.chip_name = ctk.CTkLabel(self.chip, text="", font=self.F(14, "bold"), text_color=CREAM)
        self.chip_name.pack(side="left", padx=(0, 6))
        ctk.CTkButton(self.chip, text="Salir", width=44, height=24, corner_radius=2, fg_color="transparent",
                      hover_color=BAR_2, text_color=MUTED, font=self.F(12, slant="italic"),
                      command=self.sign_out).pack(side="left")
        self.chip.place(relx=1.0, x=-18, y=11, anchor="ne")

    def open_tab(self, key):
        for k, (b, x) in self.tabs.items():
            b.configure(text_color=GOLD if k == key else MUTED, fg_color=BAR_2 if k == key else "transparent")
        self.underline.place(x=self.tabs[key][1], y=TOP - 5)
        for k, v in self.views.items():
            v.place(x=24, y=TOP + 20) if k == key else v.place_forget()

    # ----- barra inferior
    def build_bottom(self):
        y = H - BOT
        self.bottom = ctk.CTkFrame(self, width=W, height=BOT, fg_color=BAR, corner_radius=0)
        self.bottom.place(x=0, y=y)
        ctk.CTkFrame(self.bottom, width=W, height=2, fg_color=GOLD_D, corner_radius=0).place(x=0, y=0)

        card = ctk.CTkFrame(self.bottom, width=250, height=60, fg_color=BAR_2, border_color=GOLD_D,
                            border_width=1, corner_radius=2)
        card.place(x=22, y=20)
        card.pack_propagate(False)
        ctk.CTkLabel(card, text="⚜", width=44, height=44, fg_color=PURPLE, text_color=GOLD,
                     font=self.F(24)).pack(side="left", padx=8)
        col = ctk.CTkFrame(card, fg_color="transparent")
        col.pack(side="left")
        ctk.CTkLabel(col, text=APP_NAME, font=self.F(15, "bold"), text_color=CREAM, anchor="w").pack(anchor="w")
        ctk.CTkLabel(col, text=f"Forge {CFG['minecraft_version']}", font=self.F(11), text_color=MUTED,
                     anchor="w").pack(anchor="w")

        self.play = ctk.CTkButton(self.bottom, text="JUGAR", width=300, height=62, corner_radius=2,
                                  fg_color=GREEN, hover_color=GREEN_H, border_color=GREEN_D, border_width=3,
                                  text_color="white", font=self.F(26, "bold"), command=self.start_game)
        self.play.place(relx=0.5, y=14, anchor="n")

        self.status = ctk.CTkLabel(self.bottom, text="Listo para la aventura", font=self.F(12), text_color=MUTED,
                                   wraplength=270, justify="right", anchor="e")
        self.status.place(relx=1.0, x=-22, y=24, anchor="ne")
        self.bar = ctk.CTkProgressBar(self.bottom, width=W, height=6, corner_radius=0, fg_color=TRACK,
                                      progress_color=GREEN_H)
        self.bar.set(0)
        self.bar.place(x=0, y=BOT - 6)

    # ----- paneles
    def build_login_panel(self):
        p = self.panel(340, 330)
        ctk.CTkLabel(p, text=APP_NAME, font=self.F(36, "bold"), text_color=GOLD).pack(pady=(26, 0))
        ctk.CTkLabel(p, text="Reino de rol medieval", font=self.F(13, slant="italic"),
                     text_color=MUTED).pack()
        ctk.CTkLabel(p, text="─────  ⚜  ─────", font=self.F(13), text_color=GOLD_D).pack(pady=(8, 16))
        self.ms_img = ctk.CTkImage(ms_icon(), size=(20, 20))
        self.btn_ms = ctk.CTkButton(p, text="  Iniciar sesión con Microsoft", image=self.ms_img, width=290,
                                    height=48, corner_radius=2, fg_color=PURPLE, hover_color=PURPLE_H,
                                    border_color=GOLD, border_width=1, text_color=CREAM,
                                    font=self.F(15, "bold"), command=self.start_ms_login)
        self.btn_ms.pack()
        if CFG.get("allow_offline", False):
            self.off_entry = ctk.CTkEntry(p, width=290, height=34, corner_radius=2, fg_color=PANEL_2,
                                          border_color=GOLD_D, text_color=CREAM, font=self.F(13),
                                          placeholder_text="Nombre de jugador (sin conexión)")
            self.off_entry.pack(pady=(16, 6))
            self.off_entry.insert(0, self.s.get("offline_name", ""))
            ctk.CTkButton(p, text="Jugar sin conexión", width=290, height=28, fg_color="transparent",
                          hover_color=PURPLE, text_color=MUTED, font=self.F(12, slant="italic"),
                          command=self.start_offline).pack()
        self.login_msg = ctk.CTkLabel(p, text="", font=self.F(12), text_color=RED, wraplength=290)
        self.login_msg.pack(pady=(10, 0))
        self.login_panel = p

    def build_home_panel(self):
        p = self.panel(320, 150)
        ctk.CTkLabel(p, text=APP_NAME, font=self.F(30, "bold"), text_color=GOLD).pack(pady=(18, 0))
        ctk.CTkLabel(p, text="Reino de rol medieval", font=self.F(13, slant="italic"),
                     text_color=MUTED).pack()
        ctk.CTkLabel(p, text="─────  ⚜  ─────", font=self.F(13), text_color=GOLD_D).pack(pady=(6, 6))
        ip = CFG.get("server_ip") or "—"
        ctk.CTkLabel(p, text=f"Servidor: {ip}", font=self.F(12), text_color=CREAM).pack()
        self.views["play"] = p

    def build_skin_panel(self):
        p = self.panel(320, 400)
        ctk.CTkLabel(p, text="Tu aspecto", font=self.F(22, "bold"), text_color=GOLD).pack(pady=(20, 0))
        self.skin_src = ctk.CTkLabel(p, text="", font=self.F(12, slant="italic"), text_color=MUTED)
        self.skin_src.pack(pady=(0, 10))
        self.gold_btn(p, "Elegir skin (.png)…", self.pick_skin).pack(pady=4)
        self.variant = ctk.CTkSegmentedButton(p, values=["Steve (brazos 4 px)", "Alex (brazos 3 px)"], width=290,
                                              corner_radius=2, fg_color=PANEL_2, selected_color=GOLD_D,
                                              selected_hover_color=GOLD, unselected_color=PANEL_2,
                                              unselected_hover_color=PURPLE, text_color=CREAM,
                                              font=self.F(12), command=self.on_variant)
        self.variant.pack(pady=4)
        self.gold_btn(p, "Usar la skin de mi cuenta", self.reset_skin).pack(pady=4)
        ctk.CTkFrame(p, width=270, height=1, fg_color=GOLD_D).pack(pady=10)
        self.btn_apply = self.gold_btn(p, "Aplicar a mi cuenta de Minecraft", self.apply_to_account,
                                       fg=GREEN_D, hover=GREEN)
        self.btn_apply.pack(pady=4)
        self.gold_btn(p, "Enviar a More Player Models", self.send_to_mpm).pack(pady=4)
        self.skin_msg = ctk.CTkLabel(p, text="", font=self.F(12), text_color=MUTED, wraplength=290)
        self.skin_msg.pack(pady=(8, 0))
        self.views["skin"] = p

    def build_settings_panel(self):
        p = self.panel(320, 250)
        ctk.CTkLabel(p, text="Ajustes", font=self.F(22, "bold"), text_color=GOLD).pack(pady=(20, 8))
        self.ram_lbl = ctk.CTkLabel(p, text="", font=self.F(13), text_color=CREAM)
        self.ram_lbl.pack()
        self.ram = ctk.CTkSlider(p, from_=2, to=16, number_of_steps=14, width=270, fg_color=TRACK,
                                 progress_color=GOLD_D, button_color=GOLD, button_hover_color=CREAM,
                                 command=self.on_ram)
        self.ram.set(self.s.get("ram_gb", CFG.get("ram_default_gb", 6)))
        self.ram.pack(pady=(4, 14))
        self.on_ram(self.ram.get())
        self.gold_btn(p, "Abrir carpeta del juego", self.open_folder).pack(pady=4)
        self.gold_btn(p, "Cerrar sesión", self.sign_out).pack(pady=4)
        self.views["settings"] = p

    def on_ram(self, v):
        self.ram_lbl.configure(text=f"Memoria RAM: {int(v)} GB")

    def open_folder(self):
        if sys.platform.startswith("win"):
            os.startfile(BASE)  # noqa
        else:
            subprocess.Popen(["xdg-open", str(BASE)])

    # ----- estado de sesión
    def set_logged_in(self, ok: bool):
        for b, _ in self.tabs.values():
            b.configure(state="normal" if ok else "disabled")
        self.play.configure(state="normal" if ok else "disabled")
        for v in self.views.values():
            v.place_forget()
        if ok:
            self.login_panel.place_forget()
            self.chip.place(relx=1.0, x=-18, y=11, anchor="ne")
            self.open_tab("play")
        else:
            self.chip.place_forget()
            self.underline.place_forget()
            self.login_panel.place(x=24, y=TOP + 20)
            self.btn_ms.configure(state="normal", text="  Iniciar sesión con Microsoft")
            self.skin = None
            self.refresh_scene()

    def enter_game(self, name: str):
        self.chip_name.configure(text=name)
        self.set_logged_in(True)
        self.load_skin()

    def try_restore_session(self):
        if CFG.get("microsoft_client_id") and self.s.get("ms_refresh"):
            self.btn_ms.configure(state="disabled", text="Restaurando sesión…")
            threading.Thread(target=self.restore_worker, daemon=True).start()

    def restore_worker(self):
        try:
            self.ms = microsoft_refresh(CFG["microsoft_client_id"], self.s["ms_refresh"])
            self.s["ms_refresh"] = self.ms["refresh_token"]
            save_settings(self.s)
            self.after(0, lambda: self.enter_game(self.ms["name"]))
        except Exception:
            self.s.pop("ms_refresh", None)
            self.after(0, lambda: self.btn_ms.configure(state="normal", text="  Iniciar sesión con Microsoft"))

    def start_ms_login(self):
        cid = CFG.get("microsoft_client_id", "")
        if not cid:
            self.login_msg.configure(text="Falta microsoft_client_id en config.json")
            return
        self.login_msg.configure(text="")
        self.btn_ms.configure(state="disabled", text="Esperando al navegador…")
        threading.Thread(target=self.login_worker, args=(cid,), daemon=True).start()

    def login_worker(self, cid):
        try:
            self.ms = microsoft_login(cid)
            self.s["ms_refresh"] = self.ms["refresh_token"]
            save_settings(self.s)
            self.after(0, lambda: self.enter_game(self.ms["name"]))
        except mll.exceptions.AccountNotOwnMinecraft:
            self.fail_login("Esa cuenta Microsoft no tiene Minecraft Java.")
        except Exception as e:
            self.fail_login(str(e))

    def fail_login(self, msg):
        def ui():
            self.login_msg.configure(text=msg)
            self.btn_ms.configure(state="normal", text="  Iniciar sesión con Microsoft")
        self.after(0, ui)

    def start_offline(self):
        name = self.off_entry.get().strip()
        if not (3 <= len(name) <= 16 and name.replace("_", "").isalnum()):
            self.login_msg.configure(text="Nombre inválido (3-16 letras, números o _)")
            return
        self.offline, self.ms = True, None
        self.s["offline_name"] = name
        save_settings(self.s)
        self.enter_game(name)

    def sign_out(self):
        self.ms, self.offline = None, False
        self.s.pop("ms_refresh", None)
        save_settings(self.s)
        self.set_logged_in(False)

    # ----- skin
    def player_name(self):
        return self.ms["name"] if self.ms else self.s.get("offline_name", "Steve")

    def load_skin(self, force_account=False):
        def work():
            src = "Skin de tu cuenta"
            try:
                if not force_account and self.s.get("skin_custom") and CUSTOM_SKIN.exists():
                    skin = normalize_skin(Image.open(CUSTOM_SKIN))
                    slim, src = bool(self.s.get("skin_slim")), "Archivo local"
                else:
                    skin, slim = fetch_account_skin(self.ms, self.player_name())
            except Exception:
                skin, slim = None, False
            self.after(0, lambda: self.apply_skin(skin, slim, src))
        threading.Thread(target=work, daemon=True).start()

    def apply_skin(self, skin, slim, src):
        self.skin, self.slim = skin, slim
        self.skin_src.configure(text=src)
        custom = src == "Archivo local"
        self.variant.configure(state="normal" if custom else "disabled")
        self.variant.set("Alex (brazos 3 px)" if slim else "Steve (brazos 4 px)")
        if skin is not None:
            face = skin.crop((8, 8, 16, 16))
            face.alpha_composite(skin.crop((40, 8, 48, 16)))
            self.avatar_img = ctk.CTkImage(face.resize((32, 32), Image.NEAREST), size=(32, 32))
            self.chip_avatar.configure(image=self.avatar_img)
        self.refresh_scene()

    def pick_skin(self):
        p = filedialog.askopenfilename(title="Elige tu skin", filetypes=[("Skin PNG", "*.png")])
        if not p:
            return
        try:
            skin = normalize_skin(Image.open(p))
        except Exception as e:
            self.skin_msg.configure(text=str(e), text_color=RED)
            return
        SKIN_DIR.mkdir(parents=True, exist_ok=True)
        skin.save(CUSTOM_SKIN)
        slim = detect_slim(skin)
        self.s.update(skin_custom=True, skin_slim=slim)
        save_settings(self.s)
        self.skin_msg.configure(text="Skin cargada. Aplícala a tu cuenta para verla en el juego.",
                                text_color=MUTED)
        self.apply_skin(skin, slim, "Archivo local")

    def on_variant(self, value):
        self.slim = value.startswith("Alex")
        self.s["skin_slim"] = self.slim
        save_settings(self.s)
        self.refresh_scene()

    def reset_skin(self):
        self.s["skin_custom"] = False
        save_settings(self.s)
        self.skin_msg.configure(text="", text_color=MUTED)
        self.load_skin(force_account=True)

    def apply_to_account(self):
        if not self.ms:
            self.skin_msg.configure(text="Necesitas iniciar sesión con Microsoft.", text_color=RED)
            return
        if not (self.s.get("skin_custom") and CUSTOM_SKIN.exists()):
            self.skin_msg.configure(text="Primero elige un archivo de skin.", text_color=RED)
            return
        self.skin_msg.configure(text="Subiendo skin…", text_color=MUTED)

        def work():
            try:
                self.ms = microsoft_refresh(CFG["microsoft_client_id"], self.s["ms_refresh"])
                self.s["ms_refresh"] = self.ms["refresh_token"]
                save_settings(self.s)
                with open(CUSTOM_SKIN, "rb") as f:
                    r = requests.post(
                        MC_SKINS_API,
                        headers={"Authorization": f"Bearer {self.ms['access_token']}"},
                        data={"variant": "slim" if self.slim else "classic"},
                        files={"file": ("skin.png", f, "image/png")}, timeout=30)
                r.raise_for_status()
                msg, col = "Skin aplicada a tu cuenta. Puede tardar un momento en verse.", GOLD
            except Exception as e:
                msg, col = f"No se pudo subir la skin: {e}", RED
            self.after(0, lambda: self.skin_msg.configure(text=msg, text_color=col))
        threading.Thread(target=work, daemon=True).start()

    def send_to_mpm(self):
        if self.skin is None:
            self.skin_msg.configure(text="No hay skin cargada.", text_color=RED)
            return
        try:
            MPM_TEX_DIR.mkdir(parents=True, exist_ok=True)
            dest = MPM_TEX_DIR / f"{APP_NAME.lower()}_{self.player_name()}.png"
            self.skin.save(dest)
            self.skin_msg.configure(
                text=f"Guardada en la carpeta de texturas de More Player Models ({dest.name}).",
                text_color=GOLD)
        except Exception as e:
            self.skin_msg.configure(text=f"Error: {e}", text_color=RED)

    # ----- jugar
    def start_game(self):
        self.s.update(ram_gb=int(self.ram.get()))
        save_settings(self.s)
        self.play.configure(state="disabled", text="…")
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            if self.ms:
                self.set_status("Verificando sesión…")
                self.ms = microsoft_refresh(CFG["microsoft_client_id"], self.s["ms_refresh"])
                self.s["ms_refresh"] = self.ms["refresh_token"]
                save_settings(self.s)
            java = ensure_java(self.set_status)
            version_id = ensure_forge(java, self.set_status, self.set_progress)
            self.set_progress(0)
            sync_drive(self.set_status, self.set_progress)

            ram = int(self.ram.get())
            name = self.player_name()
            opts = {
                "username": name,
                "uuid": self.ms["id"] if self.ms else offline_uuid(name),
                "token": self.ms["access_token"] if self.ms else "0",
                "executablePath": java,
                "jvmArguments": [f"-Xmx{ram}G", f"-Xms{min(ram, 2)}G"],
                "launcherName": APP_NAME,
            }
            if CFG.get("server_ip"):
                opts["server"] = CFG["server_ip"]
                opts["port"] = str(CFG.get("server_port", 25565))
            cmd = mll.command.get_minecraft_command(version_id, str(BASE), opts)
            self.set_status("¡Que comience la aventura!", GOLD)
            subprocess.Popen(cmd, cwd=str(BASE))
            self.after(2500, self.destroy)
        except Exception as e:
            self.set_status(f"Error: {e}", RED)
            self.after(0, lambda: self.play.configure(state="normal", text="JUGAR"))


if __name__ == "__main__":
    Launcher().mainloop()
