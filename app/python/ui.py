
"""
GEOPORTAL PSIP
Analiza przejezdnosci terenu - BDOT10k / H3

Funkcje:
1. Interaktywna mapa OpenStreetMap
2. Edycja wag IVRF
3. Logowanie i wylogowanie z PostGIS
4. Edycja stylu i zakresu barw
5. Wyszukiwanie atrybutow
6. Kolejnosc i widocznosc warstw
7. Wspolrzedne kursora EPSG:4326
8. Wczytywanie plikow SHP
9. Pomiar odleglosci w metrach
10. Dodawanie i zapis punktow SHP
11. Legenda warstw
12. Zoom do obiektu
13. Jasny i ciemny motyw
14. Eksport mapy do PDF
15. Aktualna skala
"""

import json
import math
import os
import queue
import re
import threading
import time
import tkinter as tk
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from tkinter import ttk, messagebox, filedialog, colorchooser

from iop_weights import WAGI_IVRF

try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None


# ============================================================
# 1. KONFIGURACJA
# ============================================================

# Dostepne rozdzielczosci siatki H3.
RESOLUTIONS = (7, 8, 9)

# Macierz wag z istniejacego pliku iop_weights.py.
NAMES = []
WEIGHTS = {}
DESCRIPTIONS = {}
# Kolejność klas musi odpowiadać kolejności kolumn pobieranych z PostGIS.
for row in WAGI_IVRF:
    name = row[0]
    NAMES.append(name)
    WEIGHTS[name] = float(row[1])
    DESCRIPTIONS[name] = str(row[3])

if len(NAMES) != 68 or len(set(NAMES)) != 68:
    raise ValueError("Macierz IVRF musi zawierac 68 klas")

# Kolory domyslne: czerwony, bialy, zielony.
STYLE_DEFAULT = {
    "low": -1.0,
    "high": 1.0,
    "negative": "#ff0000",
    "middle": "#ffffff",
    "positive": "#00aa00",
}

# Serwer kafelkow podkladu OpenStreetMap.
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
OSM_AGENT = "PSIP-H3-IOP-Desktop/1.0 (educational GIS application)"

# Lokalny folder na pobrane kafelki.
CACHE_DIR = Path.home() / ".psip_h3_osm_cache"
CACHE_SECONDS = 7 * 24 * 3600

# Promien stosowany w odwzorowaniu Web Mercator.
R = 6378137.0
WORLD = 2 * math.pi * R
HALF = WORLD / 2


# ============================================================
# 2. FUNKCJE GEOGRAFICZNE
# ============================================================

def mercator(lon, lat):
    """
    Zamienia wspolrzedne EPSG:4326 na EPSG:3857.

    lon - dlugosc geograficzna
    lat - szerokosc geograficzna

    Podklad OSM wykorzystuje EPSG:3857.
    """

    lat = max(-85.05112878, min(85.05112878, lat))

    x = R * math.radians(lon)

    y = R * math.log(
        math.tan(math.pi / 4 + math.radians(lat) / 2)
    )

    return x, y


def inverse_mercator(x, y):
    """
    Transformacja odwrotna:
    EPSG:3857 -> EPSG:4326.
    """

    lon = math.degrees(x / R)

    lat = math.degrees(
        2 * math.atan(math.exp(y / R)) - math.pi / 2
    )

    return lon, lat


def polygons(geometry):
    """Pobiera zewnetrzne pierscienie poligonow GeoJSON."""

    if geometry["type"] == "Polygon":
        return [geometry["coordinates"][0]]

    if geometry["type"] == "MultiPolygon":
        return [
            item[0]
            for item in geometry["coordinates"]
            if item
        ]

    return []


@lru_cache(maxsize=8192)
def blend(color1, color2, fraction):
    """Tworzy kolor posredni pomiedzy dwoma kolorami RGB."""

    fraction = max(0, min(1, fraction))

    rgb1 = [
        int(color1[i:i + 2], 16)
        for i in (1, 3, 5)
    ]

    rgb2 = [
        int(color2[i:i + 2], 16)
        for i in (1, 3, 5)
    ]

    rgb = [
        round(a + (b - a) * fraction)
        for a, b in zip(rgb1, rgb2)
    ]

    return "#{:02x}{:02x}{:02x}".format(*rgb)


def fill_color(value, style):
    """Nadaje heksagonowi kolor wedlug wartosci IOP."""

    if value is None:
        return "#aaaaaa"

    low = style["low"]
    high = style["high"]

    value = max(low, min(high, float(value)))

    if low < 0 < high:

        if value <= 0:
            t = (value - low) / (-low)

            return blend(
                style["negative"],
                style["middle"],
                t
            )

        return blend(
            style["middle"],
            style["positive"],
            value / high
        )

    t = (value - low) / (high - low)

    if high <= 0:
        return blend(
            style["negative"],
            style["middle"],
            t
        )

    return blend(
        style["middle"],
        style["positive"],
        t
    )


def matches(value, expression):
    """
    Porownuje atrybut z warunkiem wyszukiwania.

    Przyklady:
    =0.10
    >0.10
    <=-0.05

    Dla tekstu szuka podanego fragmentu.
    """

    if value is None:
        return False

    if isinstance(value, str):
        return expression.lower() in value.lower()

    result = re.fullmatch(
        r"\s*(<=|>=|<|>|=)?\s*(-?\d+(?:[.,]\d+)?)\s*",
        expression
    )

    if result is None:
        raise ValueError("Podaj liczbe lub warunek, np. >=0.10")

    operator = result.group(1) or "="
    target = float(result.group(2).replace(",", "."))
    number = float(value)

    if operator == "<":
        return number < target
    if operator == "<=":
        return number <= target
    if operator == ">":
        return number > target
    if operator == ">=":
        return number >= target

    return math.isclose(number, target, abs_tol=0.000001)


# ============================================================
# 3. KLASA GLOWNA
# ============================================================

class App:
    """Łączy okno Tkinter, stan warstw i obsługę narzędzi mapowych."""

    def __init__(self, root):

        self.root = root
        self.root.title("PSIP - Geoportal przejezdnosci terenu")
        self.root.geometry("1460x880")
        self.root.minsize(1030, 650)

        # Dane heksagonow H3.
        self.features = []
        self.by_id = {}

        # Obiekty przypisane do elementow mapy.
        self.hit = {}
        self.selected = None
        self.active_feature = None
        self.active_layer = "IOP"

        # Wyniki wyszukiwania.
        self.search_ids = set()
        self.search_results = []

        # Wagi i styl.
        self.weights = WEIGHTS.copy()
        self.style = STYLE_DEFAULT.copy()

        # Otwarte okna narzedzi.
        self.windows = {}
        self.slider_job = None
        self.loaded_key = None

        # Skala rysowania w pikselach na metr.
        self.scale = 1.0

        # Przesuniecie widoku mapy.
        self.ox = 0.0
        self.oy = 0.0

        # Obsluga myszy.
        self.mouse_start = None
        self.last_mouse = None
        self.dragged = False

        # Pierwsza warstwa jest na wierzchu.
        self.layer_order = ["POINTS", "IOP", "OSM"]

        self.visible = {
            "POINTS": True,
            "IOP": True,
            "OSM": True,
        }

        # Dodatkowe warstwy.
        self.shp_layers = {}
        self.point_features = []

        # Tryb kursora.
        self.mode = "browse"

        # Pomiar odleglosci.
        self.measure_points = []
        self.measure_result = None

        # Dodawanie punktow.
        self.point_name = None

        # Interfejs.
        self.dark_mode = False
        self.side_canvas = None
        self.layer_rows = []

        # Kafelki podkladu OSM.
        self.tile_photos = []
        # Pamiec obrazow, aby nie skalowac kafelkow przy kazdym ruchu.
        self.tile_images = OrderedDict()
        self.tile_queue = queue.Queue()
        self.tile_pending = set()
        self.tile_lock = threading.Lock()

        # Pobieranie kafelkow poza watkiem interfejsu.
        self.pool = ThreadPoolExecutor(max_workers=3)

        self.draw_job = None

        self.create_ui()

        # Okresowo sprawdzamy pobrane kafelki.
        self.root.after(200, self.check_tiles)

        # Automatyczne polaczenie po uruchomieniu.
        self.root.after(350, self.load_data)

        self.root.protocol("WM_DELETE_WINDOW", self.close)

    # ========================================================
    # 4. GLOWNY INTERFEJS
    # ========================================================

    def create_ui(self):
        """Nowoczesny uklad: naglowek, pasek narzedzi, zakladki i mapa."""

        # Naglowek z nazwa aplikacji i aktualna skala.
        header = ttk.Frame(self.root, style="Header.TFrame", padding=(20, 14))
        header.pack(fill="x")
        brand = ttk.Frame(header, style="Header.TFrame")
        brand.pack(side="left", fill="x", expand=True)
        ttk.Label(brand, text="GEO  /  PSIP", style="Eyebrow.TLabel").pack(anchor="w")
        ttk.Label(
            brand, text="Geoportal przejezdnosci terenu",
            style="Title.TLabel"
        ).pack(anchor="w")
        ttk.Label(
            brand, text="BDOT10k  •  Wskaznik IOP  •  Siatka heksagonalna H3",
            style="Subtitle.TLabel"
        ).pack(anchor="w", pady=(3, 0))

        self.scale_label = tk.StringVar(value="Skala: —")
        ttk.Label(
            header, textvariable=self.scale_label, style="Scale.TLabel"
        ).pack(side="right", padx=10)

        # Pasek szybkiego dostepu do najczestszych czynnosci.
        toolbar = ttk.Frame(self.root, style="Toolbar.TFrame", padding=(16, 8))
        toolbar.pack(fill="x")
        shortcuts = [
            ("⌖  Dopasuj", self.fit_map),
            ("⌕  Wyszukaj", self.open_search),
            ("↔  Pomiar", self.open_measure),
            ("＋  Wczytaj SHP", self.open_shp_dialog),
            ("▤  Eksport PDF", self.open_pdf),
        ]
        for title, action in shortcuts:
            ttk.Button(
                toolbar, text=title, command=action,
                style="Toolbar.TButton"
            ).pack(side="left", padx=(0, 7))
        ttk.Button(
            toolbar, text="◐  Motyw", command=self.open_theme,
            style="Toolbar.TButton"
        ).pack(side="right")

        body = ttk.Frame(self.root, padding=(12, 12, 12, 8))
        body.pack(fill="both", expand=True)

        # Zakladki zastepuja bardzo dlugi, przewijany panel.
        sidebar = ttk.Frame(body, width=345)
        sidebar.pack(side="left", fill="y", padx=(0, 12))
        sidebar.pack_propagate(False)
        self.tabs = ttk.Notebook(sidebar)
        self.tabs.pack(fill="both", expand=True)
        self.map_tab = self.scrollable_tab("Mapa")
        self.analysis_tab = self.scrollable_tab("Analiza")
        self.tools_tab = self.scrollable_tab("Narzedzia")
        self.create_sidebar()

        # Centralna mapa. Wszystkie narzedzia GIS uzywaja tego samego Canvas.
        map_frame = ttk.Frame(body, style="Map.TFrame", padding=2)
        map_frame.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(
            map_frame, bg="#eef2f7", highlightthickness=0,
            relief="flat"
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.drag)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        self.canvas.bind("<MouseWheel>", self.zoom)
        self.canvas.bind("<Button-4>", self.zoom)
        self.canvas.bind("<Button-5>", self.zoom)
        self.canvas.bind("<Configure>", lambda event: self.schedule_draw())
        self.canvas.bind("<Motion>", self.update_cursor_coordinates)
        self.canvas.bind("<Leave>", self.clear_cursor_coordinates)

        # Pasek stanu i wspolrzednych kursora (EPSG:4326).
        status_bar = ttk.Frame(self.root, style="Footer.TFrame", padding=(18, 10))
        status_bar.pack(fill="x")
        self.status = tk.StringVar(value="Wprowadz haslo PostGIS i nacisnij Enter.")
        ttk.Label(
            status_bar, textvariable=self.status, style="Footer.TLabel"
        ).pack(side="left")
        self.cursor_coordinates = tk.StringVar(
            value="EPSG:4326  |  Lon: —    Lat: —"
        )
        ttk.Label(
            status_bar, textvariable=self.cursor_coordinates,
            style="Coordinates.TLabel"
        ).pack(side="right")
        self.set_theme(False)

    def scrollable_tab(self, title):
        """Tworzy zakladke przewijana kolkiem/przewijakiem."""
        container = ttk.Frame(self.tabs)
        self.tabs.add(container, text=title)
        viewport = tk.Canvas(container, highlightthickness=0, width=310)
        scrollbar = ttk.Scrollbar(container, orient="vertical", command=viewport.yview)
        viewport.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        viewport.pack(side="left", fill="both", expand=True)
        content = ttk.Frame(viewport, padding=8)
        win_id = viewport.create_window((0, 0), window=content, anchor="nw")
        content.bind(
            "<Configure>",
            lambda event, c=viewport: c.configure(scrollregion=c.bbox("all"))
        )
        viewport.bind(
            "<Configure>",
            lambda event, c=viewport, i=win_id: c.itemconfigure(i, width=event.width)
        )
        # Przewijanie jest ograniczone do aktualnej zakladki.
        def wheel(event):
            viewport.yview_scroll(-int(event.delta / 120), "units")
        viewport.bind("<MouseWheel>", wheel)
        self.tab_canvases = getattr(self, "tab_canvases", [])
        self.tab_canvases.append(viewport)
        return content

    # ========================================================
    # 5. PANEL BOCZNY - TRZY ZAKLADKI
    # ========================================================

    def create_sidebar(self):
        """Porzadkuje ustawienia, analizy i narzedzia w zakladkach."""
        map_side = self.map_tab
        analysis = self.analysis_tab
        tools = self.tools_tab

        # MAPA: polaczenie z PostGIS.
        db = ttk.LabelFrame(map_side, text="POLACZENIE POSTGIS", padding=12)
        db.pack(fill="x", pady=(0, 12))
        self.host = tk.StringVar(value=os.getenv("POSTGRES_HOST", "localhost"))
        self.port = tk.StringVar(value=os.getenv("POSTGRES_PORT", "5444"))
        self.database = tk.StringVar(value=os.getenv("POSTGRES_DB", "psip"))
        self.username = tk.StringVar(value=os.getenv("POSTGRES_USER", "psip"))
        self.password = tk.StringVar(value=(
            os.getenv("POSTGRES_PASSWORD") or os.getenv("PGPASSWORD") or ""
        ))
        fields = [
            ("Host", self.host), ("Port", self.port),
            ("Baza", self.database), ("Uzytkownik", self.username),
            ("Haslo", self.password)
        ]
        for caption, variable in fields:
            ttk.Label(db, text=caption).pack(anchor="w", pady=(4, 2))
            entry = ttk.Entry(
                db, textvariable=variable,
                show="*" if caption == "Haslo" else ""
            )
            entry.pack(fill="x")
            entry.bind("<Return>", lambda event: self.load_data())
            if caption == "Haslo":
                self.password_entry = entry
        row = ttk.Frame(db)
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(
            row, text="Polacz / odswiez", command=self.load_data,
            style="Primary.TButton"
        ).pack(side="left", fill="x", expand=True, padx=(0, 5))
        ttk.Button(row, text="Wyloguj", command=self.logout).pack(side="left")

        group = ttk.LabelFrame(map_side, text="ROZDZIELCZOSC H3", padding=12)
        group.pack(fill="x", pady=(0, 12))
        self.resolution = tk.StringVar(value="H3-7")
        combo = ttk.Combobox(
            group, textvariable=self.resolution,
            values=["H3-7", "H3-8", "H3-9"], state="readonly"
        )
        combo.pack(fill="x", pady=(0, 8))
        combo.bind("<<ComboboxSelected>>", lambda event: self.load_data())
        ttk.Button(group, text="Dopasuj widok mapy", command=self.fit_map).pack(fill="x")

        group = ttk.LabelFrame(map_side, text="WARSTWY  •  GORA = NA WIERZCHU", padding=12)
        group.pack(fill="x", pady=(0, 12))
        self.layer_list = tk.Listbox(
            group, height=9, exportselection=False, relief="flat",
            borderwidth=0, activestyle="none", font=("Segoe UI", 10)
        )
        self.layer_list.pack(fill="x", pady=(0, 8))
        self.layer_list.bind("<Double-Button-1>", lambda event: self.toggle_layer())
        self.layer_list.bind("<<ListboxSelect>>", self.on_layer_selected)
        buttons = ttk.Frame(group)
        buttons.pack(fill="x")
        ttk.Button(
            buttons, text="Pokaz / ukryj", command=self.toggle_layer
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            buttons, text="↑", width=3,
            command=lambda: self.move_layer(-1)
        ).pack(side="left", padx=(6, 3))
        ttk.Button(
            buttons, text="↓", width=3,
            command=lambda: self.move_layer(1)
        ).pack(side="left")
        self.refresh_layers()

        group = ttk.LabelFrame(map_side, text="LEGENDA IOP", padding=12)
        group.pack(fill="x", pady=(0, 12))
        self.legend = tk.Canvas(group, height=43, highlightthickness=0)
        self.legend.pack(fill="x")
        self.draw_legend()

        group = ttk.LabelFrame(map_side, text="WYBRANY OBIEKT", padding=12)
        group.pack(fill="x", pady=(0, 12))
        self.details = tk.StringVar(value="Kliknij obiekt na mapie.")
        ttk.Label(
            group, textvariable=self.details,
            wraplength=270, justify="left"
        ).pack(anchor="w")

        # ANALIZA: oddzielone ustawienia obliczen i symbolizacji.
        group = ttk.LabelFrame(analysis, text="INTERAKTYWNE WAGI IVRF", padding=12)
        group.pack(fill="x", pady=(0, 12))
        ttk.Label(group, text="68 klas BDOT10k • zakres wag: -1 do +1").pack(anchor="w")
        ttk.Button(
            group, text="Edytuj wagi (suwak)",
            command=self.open_weights, style="Primary.TButton"
        ).pack(fill="x", pady=(10, 5))
        self.weights_info = tk.StringVar(value="Wagi poczatkowe")
        ttk.Label(group, textvariable=self.weights_info).pack(anchor="w")

        group = ttk.LabelFrame(analysis, text="KOLORY I ZAKRES STYLU", padding=12)
        group.pack(fill="x", pady=(0, 12))
        ttk.Label(group, text="Dopasuj gradient i zakres wskaznika IOP.").pack(anchor="w")
        ttk.Button(
            group, text="Edytuj styl i zakres",
            command=self.open_style
        ).pack(fill="x", pady=(10, 5))
        self.style_info = tk.StringVar(value="Zakres: -1.00 do +1.00")
        ttk.Label(group, textvariable=self.style_info).pack(anchor="w")

        group = ttk.LabelFrame(analysis, text="WYSZUKIWANIE ATRYBUTOW", padding=12)
        group.pack(fill="x", pady=(0, 12))
        ttk.Button(
            group, text="Wyszukaj w atrybutach",
            command=self.open_search
        ).pack(fill="x", pady=(0, 6))
        self.search_info = tk.StringVar(value="Brak wyszukiwania")
        ttk.Label(group, textvariable=self.search_info).pack(anchor="w")

        # NARZEDZIA: operacje plikowe i na mapie.
        groups = [
            ("DANE PRZESTRZENNE", [
                ("Wczytaj warstwe SHP", self.open_shp_dialog),
                ("Dodaj warstwe punktowa", self.open_points),
                ("Zapisz punkty jako SHP", self.save_points_dialog),
            ]),
            ("POMIARY I NAWIGACJA", [
                ("Pomiar odleglosci", self.open_measure),
                ("Zoom do obiektu", self.open_zoom_dialog),
                ("Dopasuj wszystkie warstwy", self.fit_map),
            ]),
            ("EKSPORT I WYGLAD", [
                ("Eksport mapy do PDF", self.open_pdf),
                ("Jasny / ciemny tryb", self.open_theme),
            ]),
        ]
        for title, actions in groups:
            box = ttk.LabelFrame(tools, text=title, padding=12)
            box.pack(fill="x", pady=(0, 12))
            for caption, callback in actions:
                ttk.Button(
                    box, text=caption, command=callback
                ).pack(fill="x", pady=4)

    # ========================================================
    # 6. PANEL WARSTW - KOLEJNOSC I WIDOCZNOSC
    # ========================================================

    def layer_title(self, key):

        if key == "IOP":
            return "Wynik IOP (H3)"

        if key == "OSM":
            return "OpenStreetMap"

        if key == "POINTS":
            return "Nowe punkty"

        return self.shp_layers[key]["name"]

    def layer_legend(self, key):
        """Legenda wyswietlana bezposrednio pod warstwa."""

        if key == "IOP":
            return "    czerwony - bialy - zielony"

        if key == "OSM":
            return "    podklad rastrowy OSM"

        if key == "POINTS":
            return "    niebieskie punkty"

        kind = self.shp_layers[key]["type"]

        names = {
            "point": "punkty",
            "line": "linie",
            "polygon": "poligony"
        }

        return "    " + names[kind]

    def refresh_layers(self, selected=None):
        """Odswieza liste warstw i ich legendy."""

        self.layer_list.delete(0, tk.END)
        self.layer_rows = []

        for key in self.layer_order:

            mark = "[x]" if self.visible[key] else "[ ]"

            self.layer_list.insert(
                tk.END,
                f"{mark} {self.layer_title(key)}"
            )

            self.layer_rows.append(key)

            self.layer_list.insert(
                tk.END,
                self.layer_legend(key)
            )

            self.layer_rows.append(key)

        if selected in self.layer_order:
            index = self.layer_order.index(selected) * 2
            self.layer_list.selection_set(index)

    def chosen_layer(self):

        selection = self.layer_list.curselection()

        if not selection:
            return None

        return self.layer_rows[selection[0]]

    def on_layer_selected(self, event=None):

        key = self.chosen_layer()

        if key:
            self.active_layer = key

    def toggle_layer(self):
        """Wlacza lub wylacza zaznaczona warstwe."""

        key = self.chosen_layer()

        if key is None:
            return

        self.visible[key] = not self.visible[key]

        self.refresh_layers(key)
        self.draw_map()

    def move_layer(self, direction):
        """Przesuwa warstwe o jedna pozycje na liscie."""

        key = self.chosen_layer()

        if key is None:
            return

        old = self.layer_order.index(key)
        new = old + direction

        if 0 <= new < len(self.layer_order):

            self.layer_order[old], self.layer_order[new] = (
                self.layer_order[new],
                self.layer_order[old]
            )

            self.refresh_layers(key)
            self.draw_map()

    # ========================================================
    # 7. PODKLAD OPENSTREETMAP
    # ========================================================

    def tile_file(self, key):
        """Sciezka lokalna kafelka."""

        z, x, y = key

        return (
            CACHE_DIR
            / str(z)
            / str(x)
            / f"{y}.png"
        )

    def request_tile(self, key):
        """Zleca pobranie kafelka w osobnym watku."""

        with self.tile_lock:

            if key in self.tile_pending:
                return

            self.tile_pending.add(key)

        self.pool.submit(self.download_tile, key)

    def download_tile(self, key):
        """Pobiera kafelek lub wykorzystuje lokalny cache."""

        path = self.tile_file(key)
        success = False

        try:
            path.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            if (
                path.exists()
                and time.time() - path.stat().st_mtime
                < CACHE_SECONDS
            ):
                success = True

            else:
                z, x, y = key
                url = OSM_URL.format(z=z, x=x, y=y)

                request = urllib.request.Request(
                    url,
                    headers={"User-Agent": OSM_AGENT}
                )

                with urllib.request.urlopen(
                    request,
                    timeout=8
                ) as response:

                    data = response.read()

                path.write_bytes(data)
                success = True

        except Exception:
            # Brak internetu nie zatrzymuje aplikacji.
            success = path.exists()

        finally:
            self.tile_queue.put((key, success))

    def check_tiles(self):
        """Sprawdza, czy pobrano nowe kafelki."""

        changed = False

        while True:

            try:
                key, success = self.tile_queue.get_nowait()

            except queue.Empty:
                break

            with self.tile_lock:
                self.tile_pending.discard(key)

            if success:
                changed = True

        if changed and self.visible.get("OSM", False):
            self.schedule_draw()

        self.root.after(200, self.check_tiles)

    def draw_osm(self):
        """Rysuje kafelki OpenStreetMap."""

        if Image is None:
            return

        if self.scale <= 0:
            return

        width = max(self.canvas.winfo_width(), 1)
        height = max(self.canvas.winfo_height(), 1)

        # Poziom zoomu podkladu.
        z = max(
            0,
            min(
                19,
                round(math.log2(self.scale * WORLD / 256))
            )
        )

        n = 2 ** z
        tile_m = WORLD / n
        tile_px = tile_m * self.scale

        if tile_px <= 0:
            return

        left = (-self.ox / self.scale + HALF) / tile_m
        right = ((width - self.ox) / self.scale + HALF) / tile_m

        top = (HALF - self.oy / self.scale) / tile_m
        bottom = (
            HALF - (self.oy - height) / self.scale
        ) / tile_m

        x1 = math.floor(left)
        x2 = math.ceil(right)

        y1 = math.floor(top)
        y2 = math.ceil(bottom)

        # Ograniczamy liczbe jednoczesnych kafelkow.
        if (x2 - x1) * (y2 - y1) > 64:
            return

        size = max(1, round(tile_px))

        for tx in range(x1, x2):

            if not 0 <= tx < n:
                continue

            for ty in range(y1, y2):

                if not 0 <= ty < n:
                    continue

                key = (z, tx, ty)
                path = self.tile_file(key)

                if not path.exists():
                    self.request_tile(key)
                    continue

                try:
                    # LRU: nie przeskalowujemy kafelka ponownie,
                    # jesli juz zostal wyswietlony w tym rozmiarze.
                    cache_key = (z, tx, ty, size)
                    photo = self.tile_images.get(cache_key)
                    if photo is None:
                        with Image.open(path) as image:
                            resized = image.convert("RGB").resize(
                                (size, size), Image.Resampling.BILINEAR
                            )
                        photo = ImageTk.PhotoImage(resized)
                        self.tile_images[cache_key] = photo
                        if len(self.tile_images) > 90:
                            self.tile_images.popitem(last=False)
                    else:
                        self.tile_images.move_to_end(cache_key)
                    self.tile_photos.append(photo)

                    wx = -HALF + tx * tile_m
                    wy = HALF - ty * tile_m

                    sx = wx * self.scale + self.ox
                    sy = -wy * self.scale + self.oy

                    self.canvas.create_image(
                        sx,
                        sy,
                        image=photo,
                        anchor="nw"
                    )

                except Exception:
                    pass

    def schedule_draw(self):

        if self.draw_job is None:
            self.draw_job = self.root.after(
                100,
                self.deferred_draw
            )

    def deferred_draw(self):

        self.draw_job = None
        self.draw_map()

    # ========================================================
    # 8. LOGOWANIE I WCZYTYWANIE DANYCH POSTGIS
    # ========================================================

    def signature(self):
        """Zwraca aktualne parametry polaczenia."""

        return (
            self.host.get(),
            self.port.get(),
            self.database.get(),
            self.username.get(),
            self.password.get(),
            self.resolution.get()
        )

    def load_data(self):
        """Pobiera heksagony i wyniki IOP z PostGIS."""

        if not self.password.get():
            self.status.set(
                "Wpisz haslo PostGIS i nacisnij Enter."
            )
            return

        if self.signature() == self.loaded_key and self.features:
            return

        try:
            import psycopg2

        except ImportError:
            messagebox.showerror(
                "Biblioteka",
                "Zainstaluj psycopg2-binary w PyCharm."
            )
            return

        resolution = int(
            self.resolution.get().split("-")[1]
        )

        # Pobieramy 68 znormalizowanych atrybutow.
        columns = ", ".join(
            f'n."n_{name}"'
            for name in NAMES
        )

        # h3_id łączy geometrię komórki z atrybutami tej samej komórki.
        sql = f"""
            SELECT
                h.h3_id,
                h.wsp_iop_norm,
                h.liczba_klas_iop,
                ST_AsGeoJSON(
                    ST_Transform(h.geom, 4326), 9
                ),
                {columns}
            FROM grid.h3_r{resolution} AS h
            JOIN grid.iop_h3_r{resolution} AS n
                ON h.h3_id = n.h3_id
            ORDER BY h.h3_id
        """

        self.status.set(
            f"Wczytywanie H3-{resolution}..."
        )
        self.root.update_idletasks()

        try:
            with psycopg2.connect(
                host=self.host.get(),
                port=int(self.port.get()),
                dbname=self.database.get(),
                user=self.username.get(),
                password=self.password.get(),
                connect_timeout=8
            ) as connection:

                connection.set_session(readonly=True)

                with connection.cursor() as cursor:
                    cursor.execute(sql)
                    rows = cursor.fetchall()

        except Exception as error:
            messagebox.showerror(
                "Blad PostGIS",
                str(error)
            )

            self.status.set(
                "Nie udalo sie wczytac warstwy."
            )
            return

        features = []

        for row in rows:

            if not row[3]:
                continue

            geometry = json.loads(row[3])
            rings = []

            for polygon in polygons(geometry):

                ring = [
                    mercator(float(p[0]), float(p[1]))
                    for p in polygon
                ]

                if len(ring) >= 3:
                    rings.append(ring)

            if not rings:
                continue

            xs = [
                p[0]
                for ring in rings
                for p in ring
            ]

            ys = [
                p[1]
                for ring in rings
                for p in ring
            ]

            features.append({
                "id": str(row[0]),
                "stored_iop": (
                    float(row[1])
                    if row[1] is not None
                    else None
                ),
                "classes": int(row[2] or 0),
                "norm": [
                    float(v or 0)
                    for v in row[4:]
                ],
                "rings": rings,
                "bbox": (
                    min(xs),
                    min(ys),
                    max(xs),
                    max(ys)
                ),
            })

        self.features = features

        self.by_id = {
            feature["id"]: feature
            for feature in features
        }

        self.loaded_key = self.signature()

        self.selected = None
        self.active_feature = None
        self.active_layer = "IOP"

        self.clear_search(redraw=False)
        self.recompute_iop(redraw=False)

        self.close_window("search")

        self.details.set(
            "Kliknij heksagon na mapie."
        )

        self.status.set(
            f"Wczytano {len(features)} heksagonow H3-{resolution}."
        )

        self.root.after(80, self.fit_map)

    # ========================================================
    # 9. PRZELICZENIE IOP PO ZMIANIE WAG
    # ========================================================

    def recompute_iop(self, redraw=True):
        """
        IOP = suma(w_i * K_i) / n

        w_i - waga klasy
        K_i - wartosc znormalizowana
        n   - liczba uwzglednionych klas

        Nie zapisujemy wynikow do PostGIS.
        """

        default = self.weights == WEIGHTS

        for feature in self.features:

            if (
                default
                and feature["stored_iop"] is not None
            ):
                feature["iop"] = feature["stored_iop"]

            else:
                count = feature["classes"]

                total = 0.0
                for index, name in enumerate(NAMES):
                    total += feature["norm"][index] * self.weights[name]

                if count > 0:
                    feature["iop"] = round(total / count, 2)
                else:
                    feature["iop"] = 0.0

        changed = sum(
            self.weights[name] != WEIGHTS[name]
            for name in NAMES
        )

        self.weights_info.set(
            f"Zmienione klasy: {changed}/68"
        )

        if redraw:
            self.clear_search(redraw=False)
            self.draw_map()
            self.show_selected()

    # ========================================================
    # 10. WYLOGOWANIE
    # ========================================================

    def logout(self):
        """Wyczyszczenie hasla i danych sesji."""

        if self.slider_job is not None:
            self.root.after_cancel(self.slider_job)
            self.slider_job = None

        for key in list(self.windows):
            self.close_window(key)

        self.password.set("")

        self.features.clear()
        self.by_id.clear()
        self.tile_images.clear()

        self.shp_layers.clear()
        self.point_features.clear()

        self.layer_order = ["POINTS", "IOP", "OSM"]

        self.visible = {
            "POINTS": True,
            "IOP": True,
            "OSM": True,
        }

        self.refresh_layers()

        self.mode = "browse"

        self.canvas.configure(cursor="arrow")

        self.measure_points.clear()
        self.active_feature = None

        self.loaded_key = None
        self.selected = None

        self.clear_search(redraw=False)

        self.weights = WEIGHTS.copy()
        self.style = STYLE_DEFAULT.copy()

        self.weights_info.set("Wagi poczatkowe")
        self.style_info.set("Zakres: -1.00 do +1.00")

        self.details.set("Kliknij heksagon na mapie.")

        self.scale_label.set("Skala: —")
        self.clear_cursor_coordinates()

        self.draw_legend()
        self.draw_map()

        self.status.set(
            "Wylogowano. Wpisz haslo i nacisnij Enter."
        )

        self.password_entry.focus_set()

    # ========================================================
    # 11. RYSOWANIE MAPY
    # ========================================================

    def fit_map(self):
        """Dopasowuje wszystkie obiekty do ekranu."""

        boxes = [
            feature["bbox"]
            for feature in self.features
        ]

        boxes += [
            feature["bbox"]
            for feature in self.point_features
        ]

        for layer in self.shp_layers.values():
            boxes += [
                feature["bbox"]
                for feature in layer["features"]
            ]

        if not boxes:
            return

        x1 = min(box[0] for box in boxes)
        y1 = min(box[1] for box in boxes)
        x2 = max(box[2] for box in boxes)
        y2 = max(box[3] for box in boxes)

        width = max(self.canvas.winfo_width(), 100)
        height = max(self.canvas.winfo_height(), 100)

        self.scale = min(
            0.90 * width / max(x2 - x1, 1),
            0.90 * height / max(y2 - y1, 1)
        )

        self.ox = (
            width / 2
            - (x1 + x2) / 2 * self.scale
        )

        self.oy = (
            height / 2
            + (y1 + y2) / 2 * self.scale
        )

        self.draw_map()

    def draw_map(self):
        """
        Rysuje wszystkie widoczne warstwy.

        Kolejnosc jest odwrotna do listy,
        poniewaz rysujemy od dolu do gory.
        """

        self.canvas.delete("all")
        self.hit.clear()
        self.tile_photos.clear()

        for key in reversed(self.layer_order):

            if not self.visible.get(key, False):
                continue

            if key == "OSM":
                self.draw_osm()

            elif key == "IOP":
                self.draw_hexagons()

            elif key == "POINTS":
                self.draw_vector_points(
                    self.point_features,
                    "#0069cc"
                )

            else:
                self.draw_imported_layer(
                    self.shp_layers[key]
                )

        self.draw_measure_points()

        if self.visible.get("OSM", False):

            width = self.canvas.winfo_width()
            height = self.canvas.winfo_height()

            self.canvas.create_rectangle(
                max(0, width - 210),
                max(0, height - 26),
                width,
                height,
                fill="white",
                outline=""
            )

            self.canvas.create_text(
                width - 7,
                height - 13,
                anchor="e",
                text="© OpenStreetMap contributors",
                fill="#303030"
            )

        self.update_scale()

    def draw_hexagons(self):
        """Wizualizacja wynikow IOP."""

        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        for feature in self.features:
            if not self.in_view(feature, width, height):
                continue

            if feature["id"] == self.selected and self.active_layer == "IOP":
                outline = "#111111"
                line_width = 3
            elif feature["id"] in self.search_ids:
                outline = "#0066ff"
                line_width = 2
            else:
                outline = "#696969"
                line_width = 0.5

            color = fill_color(
                feature["iop"],
                self.style
            )

            for ring in feature["rings"]:

                points = []

                for x, y in ring:

                    points.extend((
                        x * self.scale + self.ox,
                        -y * self.scale + self.oy
                    ))

                item = self.canvas.create_polygon(
                    points,
                    fill=color,
                    outline=outline,
                    width=line_width,
                    stipple="gray50"
                )

                self.hit[item] = feature

    # ========================================================
    # 12. WSPOLRZEDNE KURSORA I SKALA
    # ========================================================

    def update_cursor_coordinates(self, event):
        """Pokazuje wspolrzedne myszy w EPSG:4326."""

        if self.scale <= 0:
            return

        x = (event.x - self.ox) / self.scale
        y = (self.oy - event.y) / self.scale

        lon, lat = inverse_mercator(x, y)

        self.cursor_coordinates.set(
            f"EPSG:4326 | Lon: {lon:.6f}° "
            f"Lat: {lat:.6f}°"
        )

    def clear_cursor_coordinates(self, event=None):

        self.cursor_coordinates.set(
            "EPSG:4326 | Lon: —  Lat: —"
        )

    def update_scale(self):
        """Orientacyjna skala ekranowa 1:n."""

        if self.scale <= 0:
            self.scale_label.set("Skala: —")
            return

        dpi = self.root.winfo_fpixels("1i")

        # Web Mercator powiększa odległości wraz z szerokością geograficzną.
        # Skalę podajemy dla środka widocznej mapy, także dla samego SHP.
        center_y = (self.oy - self.canvas.winfo_height() / 2) / self.scale
        center_y = max(-HALF, min(HALF, center_y))
        _, latitude = inverse_mercator(0, center_y)
        ground_factor = math.cos(math.radians(latitude))
        denominator = dpi * ground_factor / (0.0254 * self.scale)

        formatted = (
            f"{denominator:,.0f}".replace(",", " ")
        )

        self.scale_label.set(
            f"Skala 1:{formatted}"
        )

    def draw_legend(self):
        """Gradient barw dla aktualnego zakresu IOP."""

        self.legend.delete("all")

        low = self.style["low"]
        high = self.style["high"]

        for x in range(240):

            value = low + (high - low) * x / 239

            self.legend.create_line(
                x,
                0,
                x,
                19,
                fill=fill_color(value, self.style)
            )

        self.legend.create_text(
            1, 32,
            text=f"{low:+.2f}",
            anchor="w"
        )

        self.legend.create_text(
            239, 32,
            text=f"{high:+.2f}",
            anchor="e"
        )

        if low < 0 < high:

            zero_x = 239 * (-low) / (high - low)

            self.legend.create_text(
                zero_x,
                32,
                text="0"
            )

    # ========================================================
    # 13. OBSLUGA MYSZY
    # ========================================================

    def press(self, event):

        self.mouse_start = (event.x, event.y)
        self.last_mouse = self.mouse_start
        self.dragged = False

    def drag(self, event):
        """Przesuwanie mapy przez przytrzymanie myszy."""

        if self.last_mouse is None:
            return

        dx = event.x - self.last_mouse[0]
        dy = event.y - self.last_mouse[1]

        self.ox += dx
        self.oy += dy

        self.last_mouse = (event.x, event.y)

        if self.mouse_start is not None:

            if (
                abs(event.x - self.mouse_start[0]) > 3
                or abs(event.y - self.mouse_start[1]) > 3
            ):
                self.dragged = True

        self.canvas.move("all", dx, dy)

        self.update_cursor_coordinates(event)

    def release(self, event):
        """Klikniecie wybiera obiekt lub obsluguje narzedzie."""

        if not self.dragged:

            if self.mode in ("measure", "add_point"):

                self.map_tool_click(
                    event.x,
                    event.y
                )

            else:

                items = self.canvas.find_overlapping(
                    event.x,
                    event.y,
                    event.x,
                    event.y
                )

                for item in reversed(items):

                    if item not in self.hit:
                        continue

                    feature = self.hit[item]

                    self.active_layer = feature.get(
                        "layer",
                        "IOP"
                    )

                    self.active_feature = feature
                    self.selected = feature["id"]

                    self.show_selected()
                    break

        self.last_mouse = None
        self.mouse_start = None
        # Odroczony redraw: kilka szybkich zdarzen myszy
        # zostaje polaczonych w jedno rysowanie.
        self.schedule_draw()

    def zoom(self, event):
        """Przyblizanie i oddalanie kolkiem myszy."""

        if not (
            self.features
            or self.shp_layers
            or self.point_features
        ):
            return

        if (
            getattr(event, "num", None) == 4
            or getattr(event, "delta", 0) > 0
        ):
            factor = 1.2

        else:
            factor = 1 / 1.2

        new_scale = self.scale * factor

        if not 1e-8 <= new_scale <= 50:
            return

        # Powiekszamy wzgledem polozenia kursora.
        self.ox = (
            event.x
            - factor * (event.x - self.ox)
        )

        self.oy = (
            event.y
            - factor * (event.y - self.oy)
        )

        self.scale = new_scale

        self.schedule_draw()

    # ========================================================
    # 14. WYBOR I ZOOM DO OBIEKTU
    # ========================================================

    def show_selected(self):
        """Pokazuje atrybuty wybranego obiektu."""

        feature = self.active_feature

        if feature is None:
            feature = self.by_id.get(self.selected)

        if feature is None:
            return

        if self.active_layer == "IOP":

            self.details.set(
                f"H3 ID: {feature['id']}\n"
                f"IOP: {feature['iop']:+.2f}\n"
                f"Liczba klas: {feature['classes']}\n"
                "Geometria: EPSG:4326"
            )

        else:

            attributes = feature.get("attrs", {})

            lines = [
                f"{name}: {value}"
                for name, value in list(attributes.items())[:9]
            ]

            self.details.set(
                f"Warstwa: {self.layer_title(self.active_layer)}\n"
                + "\n".join(lines)
            )

    def focus_feature(self, feature, layer="IOP", zoom=True):
        """Przesuwa mape i przybliza do obiektu."""

        x1, y1, x2, y2 = feature["bbox"]

        width = max(self.canvas.winfo_width(), 100)
        height = max(self.canvas.winfo_height(), 100)

        if zoom:

            self.scale = min(
                0.60 * width / max(x2 - x1, 100),
                0.60 * height / max(y2 - y1, 100)
            )

            self.scale = min(self.scale, 50)

        self.ox = (
            width / 2
            - (x1 + x2) / 2 * self.scale
        )

        self.oy = (
            height / 2
            + (y1 + y2) / 2 * self.scale
        )

        self.active_layer = layer
        self.active_feature = feature
        self.selected = feature["id"]

        self.show_selected()
        self.draw_map()

    # ========================================================
    # 15. OKNA NARZEDZI
    # ========================================================

    def open_window(self, key, title, width, height):
        """
        Kazdy przycisk otwiera osobne okno.

        Okno Toplevel nie blokuje mapy.
        Jest to wazne dla pomiarow i dodawania punktow.
        """

        existing = self.windows.get(key)

        if (
            existing is not None
            and existing.winfo_exists()
        ):
            existing.lift()
            return None

        window = tk.Toplevel(self.root)

        window.title(title)
        window.geometry(f"{width}x{height}")

        self.windows[key] = window

        window.protocol(
            "WM_DELETE_WINDOW",
            lambda: (
                self.finish_mode(key)
                if key in ("points", "measure")
                else self.close_window(key)
            )
        )

        return window

    def close_window(self, key):

        window = self.windows.pop(key, None)

        if window is not None and window.winfo_exists():
            window.destroy()

    # ========================================================
    # 16. WYSZUKIWANIE ATRYBUTOW
    # ========================================================

    def available_object_layers(self):

        return [
            key
            for key in self.layer_order
            if key != "OSM"
        ]

    def layer_features(self, key):

        if key == "IOP":
            return self.features

        if key == "POINTS":
            return self.point_features

        return self.shp_layers[key]["features"]

    def get_attribute(self, feature, name):
        """Pobiera atrybut obiektu do wyszukiwarki."""

        if feature.get("layer") not in (None, "IOP"):

            if name == "ID":
                return feature["id"]

            return feature["attrs"].get(name)

        if name == "h3_id":
            return feature["id"]

        if name == "resolution":
            return int(self.resolution.get().split("-")[1])

        if name == "wsp_iop_norm":
            return feature["iop"]

        if name == "liczba_klas_iop":
            return feature["classes"]

        if name.startswith("n_") and name[2:] in NAMES:

            index = NAMES.index(name[2:])

            return feature["norm"][index]

        return None

    def open_search(self):

        keys = [
            key
            for key in self.available_object_layers()
            if self.layer_features(key)
        ]

        if not keys:
            messagebox.showinfo(
                "Wyszukiwanie",
                "Najpierw wczytaj warstwe."
            )
            return

        window = self.open_window(
            "search",
            "Wyszukiwanie w atrybutach",
            570,
            475
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=15)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Wybierz warstwe i jej atrybut:"
        ).pack(anchor="w")

        default_layer = (
            self.active_layer
            if self.active_layer in keys
            else keys[0]
        )

        self.search_layer = tk.StringVar(
            value=default_layer
        )

        layer_box = ttk.Combobox(
            frame,
            textvariable=self.search_layer,
            values=keys,
            state="readonly"
        )

        layer_box.pack(fill="x", pady=6)

        layer_box.bind(
            "<<ComboboxSelected>>",
            lambda event: self.refresh_search_attributes()
        )

        self.search_attribute = tk.StringVar()

        self.search_attribute_box = ttk.Combobox(
            frame,
            textvariable=self.search_attribute,
            state="readonly"
        )

        self.search_attribute_box.pack(
            fill="x",
            pady=(0, 8)
        )

        ttk.Label(
            frame,
            text="Wartosc lub warunek, np. >=0.10:"
        ).pack(anchor="w")

        self.search_query = tk.StringVar()

        entry = ttk.Entry(
            frame,
            textvariable=self.search_query
        )
        entry.pack(fill="x", pady=6)

        entry.bind(
            "<Return>",
            lambda event: self.run_search()
        )

        ttk.Button(
            frame,
            text="Wyszukaj",
            command=self.run_search
        ).pack(fill="x", pady=4)

        ttk.Button(
            frame,
            text="Wyczysc wyniki",
            command=self.clear_search
        ).pack(fill="x", pady=4)

        self.search_summary = tk.StringVar(
            value="Podaj wartosc do wyszukania."
        )

        ttk.Label(
            frame,
            textvariable=self.search_summary
        ).pack(anchor="w", pady=6)

        holder = ttk.Frame(frame)
        holder.pack(fill="both", expand=True)

        scrollbar = ttk.Scrollbar(holder)
        scrollbar.pack(side="right", fill="y")

        self.search_list = tk.Listbox(
            holder,
            exportselection=False,
            yscrollcommand=scrollbar.set
        )

        self.search_list.pack(
            side="left",
            fill="both",
            expand=True
        )

        scrollbar.configure(
            command=self.search_list.yview
        )

        self.search_list.bind(
            "<<ListboxSelect>>",
            self.select_search_result
        )

        self.refresh_search_attributes()

    def refresh_search_attributes(self):
        """Wyswietla atrybuty wybranej warstwy."""

        key = self.search_layer.get()

        if key == "IOP":

            attributes = [
                "h3_id",
                "resolution",
                "wsp_iop_norm",
                "liczba_klas_iop"
            ] + ["n_" + name for name in NAMES]

        elif key == "POINTS":

            attributes = [
                "ID",
                "nazwa",
                "lon",
                "lat"
            ]

        else:

            attributes = [
                "ID"
            ] + self.shp_layers[key]["fields"]

        self.search_attribute_box["values"] = attributes
        self.search_attribute.set(attributes[0])

    def run_search(self):
        """Wyszukuje obiekty spelniajace warunek."""

        key = self.search_layer.get()
        attribute = self.search_attribute.get()
        query = self.search_query.get().strip()

        if not query:
            return

        try:

            results = [
                feature
                for feature in self.layer_features(key)
                if matches(
                    self.get_attribute(feature, attribute),
                    query
                )
            ]

        except ValueError as error:

            messagebox.showerror(
                "Niepoprawny warunek",
                str(error)
            )
            return

        self.search_results = results

        self.search_ids = {
            feature["id"]
            for feature in results
        }

        self.search_list.delete(0, tk.END)

        for feature in results[:3000]:

            value = self.get_attribute(
                feature,
                attribute
            )

            self.search_list.insert(
                tk.END,
                f"{feature['id']} | {value}"
            )

        self.search_summary.set(
            f"Znaleziono: {len(results)}"
        )

        self.search_info.set(
            f"Wyniki: {len(results)}"
        )

        self.visible[key] = True
        self.refresh_layers(key)

        self.draw_map()

        if results:

            self.search_list.selection_set(0)

            self.focus_feature(
                results[0],
                key
            )

    def select_search_result(self, event=None):

        selected = self.search_list.curselection()

        if not selected:
            return

        index = selected[0]

        if index < len(self.search_results):

            self.focus_feature(
                self.search_results[index],
                self.search_layer.get()
            )

    def clear_search(self, redraw=True):
        """Usuwa zaznaczenie wynikow wyszukiwania."""

        self.search_results = []
        self.search_ids.clear()

        if hasattr(self, "search_info"):
            self.search_info.set(
                "Brak wyszukiwania"
            )

        window = self.windows.get("search")

        if window is not None and window.winfo_exists():

            self.search_list.delete(0, tk.END)

            self.search_summary.set(
                "Wyniki wyczyszczone."
            )

        if redraw:
            self.draw_map()

    # ========================================================
    # 17. EDYCJA WAG IVRF
    # ========================================================

    def open_weights(self):

        if not self.features:

            messagebox.showinfo(
                "Brak danych",
                "Najpierw wczytaj warstwe H3."
            )
            return

        window = self.open_window(
            "weights",
            "Edycja wag IVRF",
            530,
            310
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=17)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Wybierz klase BDOT10k:"
        ).pack(anchor="w")

        self.weight_name = tk.StringVar(
            value=NAMES[0]
        )

        combo = ttk.Combobox(
            frame,
            textvariable=self.weight_name,
            values=NAMES,
            state="readonly"
        )

        combo.pack(fill="x", pady=6)

        combo.bind(
            "<<ComboboxSelected>>",
            lambda event: self.refresh_weight()
        )

        self.weight_description = tk.StringVar()

        ttk.Label(
            frame,
            textvariable=self.weight_description,
            wraplength=485
        ).pack(anchor="w", pady=(0, 10))

        self.weight_value = tk.DoubleVar()

        self.weight_slider = ttk.Scale(
            frame,
            from_=-1,
            to=1,
            variable=self.weight_value,
            command=self.change_weight
        )

        self.weight_slider.pack(fill="x")

        self.weight_label = tk.StringVar()

        ttk.Label(
            frame,
            textvariable=self.weight_label,
            font=("Segoe UI", 14, "bold")
        ).pack(pady=8)

        ttk.Button(
            frame,
            text="Przywroc wybrana wage",
            command=self.reset_weight
        ).pack(fill="x")

        ttk.Button(
            frame,
            text="Przywroc wszystkie wagi",
            command=self.reset_weights
        ).pack(fill="x", pady=4)

        self.refresh_weight()

    def refresh_weight(self):

        if self.slider_job is not None:
            self.root.after_cancel(self.slider_job)
            self.slider_job = None

        name = self.weight_name.get()

        self.weight_slider.configure(command="")

        self.weight_value.set(self.weights[name])

        self.weight_slider.configure(
            command=self.change_weight
        )

        self.weight_description.set(
            DESCRIPTIONS[name]
        )

        self.weight_label.set(
            f"Waga: {self.weights[name]:+.2f}"
        )

    def change_weight(self, value):
        """Zmienia wage przy uzyciu suwaka."""

        name = self.weight_name.get()

        self.weights[name] = round(
            float(value),
            2
        )

        self.weight_label.set(
            f"Waga: {self.weights[name]:+.2f}"
        )

        if self.slider_job is not None:
            self.root.after_cancel(self.slider_job)

        # Opoznienie zapobiega ciaglemu przeliczaniu.
        self.slider_job = self.root.after(
            180,
            self.recompute_iop
        )

    def reset_weight(self):

        name = self.weight_name.get()

        self.weights[name] = WEIGHTS[name]

        self.refresh_weight()
        self.recompute_iop()

    def reset_weights(self):

        self.weights = WEIGHTS.copy()

        self.refresh_weight()
        self.recompute_iop()

    # ========================================================
    # 18. EDYCJA STYLU MAPY
    # ========================================================

    def open_style(self):

        window = self.open_window(
            "style",
            "Edycja stylu IOP",
            440,
            380
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Zakres kolorowania IOP"
        ).pack(anchor="w")

        self.style_min = tk.StringVar(
            value=str(self.style["low"])
        )

        self.style_max = tk.StringVar(
            value=str(self.style["high"])
        )

        ttk.Label(
            frame,
            text="Minimalna wartosc:"
        ).pack(anchor="w", pady=(9, 0))

        ttk.Entry(
            frame,
            textvariable=self.style_min
        ).pack(fill="x")

        ttk.Label(
            frame,
            text="Maksymalna wartosc:"
        ).pack(anchor="w", pady=(9, 0))

        ttk.Entry(
            frame,
            textvariable=self.style_max
        ).pack(fill="x")

        self.edit_colors = {
            key: self.style[key]
            for key in (
                "negative",
                "middle",
                "positive"
            )
        }

        self.color_buttons = {}

        labels = [
            ("negative", "Ujemne"),
            ("middle", "Neutralne"),
            ("positive", "Dodatnie"),
        ]

        for key, label in labels:

            line = ttk.Frame(frame)
            line.pack(fill="x", pady=3)

            ttk.Label(
                line,
                text=label,
                width=12
            ).pack(side="left")

            button = tk.Button(
                line,
                text=self.edit_colors[key],
                bg=self.edit_colors[key],
                width=14,
                command=lambda k=key: self.choose_color(k)
            )

            button.pack(side="left")

            self.color_buttons[key] = button

        ttk.Button(
            frame,
            text="Zastosuj styl",
            command=self.apply_style
        ).pack(fill="x", pady=(10, 3))

        ttk.Button(
            frame,
            text="Przywroc domyslny",
            command=self.reset_style
        ).pack(fill="x")

    def choose_color(self, key):
        """Otwiera systemowe okno wyboru koloru."""

        result = colorchooser.askcolor(
            color=self.edit_colors[key],
            parent=self.windows["style"]
        )

        color = result[1]

        if color:

            self.edit_colors[key] = color

            self.color_buttons[key].configure(
                bg=color,
                text=color
            )

    def apply_style(self):
        """Stosuje zakres wartosci do symbolizacji IOP."""

        try:

            low = float(
                self.style_min.get().replace(",", ".")
            )

            high = float(
                self.style_max.get().replace(",", ".")
            )

            if not (
                math.isfinite(low)
                and math.isfinite(high)
                and -1 <= low < high <= 1
            ):
                raise ValueError

        except ValueError:

            messagebox.showerror(
                "Zakres",
                "Podaj zakres -1 <= minimum < maksimum <= 1."
            )
            return

        self.style = {
            "low": low,
            "high": high,
            **self.edit_colors
        }

        self.style_info.set(
            f"Zakres: {low:+.2f} do {high:+.2f}"
        )

        self.draw_legend()
        self.draw_map()

    def reset_style(self):
        """Przywraca oryginalna kolorystyke."""

        self.style = STYLE_DEFAULT.copy()

        self.style_info.set(
            "Zakres: -1.00 do +1.00"
        )

        window = self.windows.get("style")

        if window is not None and window.winfo_exists():

            self.style_min.set("-1.00")
            self.style_max.set("1.00")

            self.edit_colors = {
                key: self.style[key]
                for key in (
                    "negative",
                    "middle",
                    "positive"
                )
            }

            for key, button in self.color_buttons.items():

                color = self.edit_colors[key]

                button.configure(
                    bg=color,
                    text=color
                )

        self.draw_legend()
        self.draw_map()

    # ========================================================
    # 19. WCZYTYWANIE WARSTW SHP
    # ========================================================

    def open_shp_dialog(self):
        """Otwiera okno przegladania plikow na komputerze."""

        filename = filedialog.askopenfilename(
            parent=self.root,
            title="Wybierz warstwe SHP",
            filetypes=[("Shapefile", "*.shp")]
        )

        if filename:
            self.load_shp(filename)

    def load_shp(self, filename):
        """
        Wczytuje geometrię i atrybuty SHP.

        CRS odczytujemy z pliku PRJ.
        Do wyswietlania stosujemy EPSG:3857.
        """

        try:
            import shapefile
            from pyproj import CRS, Transformer

            path = Path(filename)

            reader = shapefile.Reader(
                str(path),
                encoding="utf-8",
                encodingErrors="replace"
            )

            prj = path.with_suffix(".prj")

            if prj.exists():

                source_crs = CRS.from_wkt(
                    prj.read_text(encoding="utf-8-sig")
                )

            else:

                confirm = messagebox.askyesno(
                    "Brak PRJ",
                    "Brak pliku PRJ.\n"
                    "Czy przyjac EPSG:4326?"
                )

                if not confirm:
                    reader.close()
                    return

                source_crs = CRS.from_epsg(4326)

            transformer = Transformer.from_crs(
                source_crs,
                3857,
                always_xy=True
            )

            fields = [
                field[0]
                for field in reader.fields[1:]
            ]

            items = []
            kind = None

            layer_id = f"SHP_{len(self.shp_layers) + 1}"

            while layer_id in self.shp_layers:
                layer_id += "_"

            for index, record in enumerate(
                reader.iterShapeRecords()
            ):

                shape = record.shape
                shape_type = shape.shapeType

                if shape_type == shapefile.NULL:
                    continue

                if shape_type in (1, 11, 21, 8, 18, 28):
                    current_kind = "point"

                elif shape_type in (3, 13, 23):
                    current_kind = "line"

                elif shape_type in (5, 15, 25):
                    current_kind = "polygon"

                else:
                    continue

                if kind is None:
                    kind = current_kind

                if current_kind != kind:
                    continue

                points = [
                    transformer.transform(
                        float(p[0]),
                        float(p[1])
                    )
                    for p in shape.points
                ]

                if not points:
                    continue

                if current_kind == "point":

                    parts = [
                        [point]
                        for point in points
                    ]

                else:

                    breaks = list(shape.parts)
                    breaks.append(len(points))

                    parts = [
                        points[breaks[i]:breaks[i + 1]]
                        for i in range(len(breaks) - 1)
                    ]

                xs = [p[0] for p in points]
                ys = [p[1] for p in points]

                attributes = dict(
                    zip(fields, record.record)
                )

                items.append({
                    "id": f"{layer_id}:{index}",
                    "layer": layer_id,
                    "parts": parts,
                    "attrs": attributes,
                    "bbox": (
                        min(xs),
                        min(ys),
                        max(xs),
                        max(ys)
                    )
                })

            reader.close()

            if not items:
                raise ValueError(
                    "Brak obslugiwanych geometrii SHP."
                )

            self.shp_layers[layer_id] = {
                "name": path.stem,
                "type": kind,
                "features": items,
                "fields": fields,
                "source": str(path)
            }

            # Nowa warstwa trafia na gore listy.
            self.layer_order.insert(0, layer_id)
            self.visible[layer_id] = True

            self.refresh_layers(layer_id)
            self.fit_feature_group(items)

            self.status.set(
                f"Wczytano SHP: {path.name}"
            )

        except ImportError:

            messagebox.showerror(
                "Biblioteki",
                "Zainstaluj pyshp i pyproj."
            )

        except Exception as error:

            messagebox.showerror(
                "Wczytywanie SHP",
                str(error)
            )

    # ========================================================
    # 20. RYSOWANIE WARSTW SHP
    # ========================================================

    def draw_vector_points(self, features, color):
        """Rysuje punktowe obiekty na mapie."""

        for feature in features:

            x, y = feature["bbox"][:2]

            sx = x * self.scale + self.ox
            sy = -y * self.scale + self.oy

            if not (
                -15 <= sx <= self.canvas.winfo_width() + 15
                and -15 <= sy <= self.canvas.winfo_height() + 15
            ):
                continue

            active = (
                self.active_feature is feature
                or feature["id"] in self.search_ids
            )

            radius = 7 if active else 5

            item = self.canvas.create_oval(
                sx - radius,
                sy - radius,
                sx + radius,
                sy + radius,
                fill=color,
                outline="#111111" if active else "#ffffff",
                width=2 if active else 1
            )

            self.hit[item] = feature

    def draw_imported_layer(self, layer):
        """Rysuje punkty, linie lub poligony SHP."""

        kind = layer["type"]

        if kind == "point":

            self.draw_vector_points(
                layer["features"],
                "#ed8b25"
            )
            return

        for feature in layer["features"]:

            if not self.in_view(feature):
                continue

            active = (
                self.active_feature is feature
                or feature["id"] in self.search_ids
            )

            for part in feature["parts"]:

                coordinates = []

                for x, y in part:

                    coordinates.extend((
                        x * self.scale + self.ox,
                        -y * self.scale + self.oy
                    ))

                if len(coordinates) < 4:
                    continue

                if kind == "line":

                    item = self.canvas.create_line(
                        coordinates,
                        fill=(
                            "#ffb800" if active
                            else "#8c26c9"
                        ),
                        width=4 if active else 2
                    )

                elif len(coordinates) >= 6:

                    item = self.canvas.create_polygon(
                        coordinates,
                        fill=(
                            "#ffcf85" if active
                            else "#69b2ff"
                        ),
                        outline="#245588",
                        width=3 if active else 1,
                        stipple="gray50"
                    )

                else:
                    continue

                self.hit[item] = feature

    # ========================================================
    # 21. DODAWANIE NOWEJ WARSTWY PUNKTOWEJ
    # ========================================================

    def open_points(self):

        window = self.open_window(
            "points",
            "Nowa warstwa punktowa",
            420,
            230
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=15)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Nazwa nowego punktu:"
        ).pack(anchor="w")

        self.point_name = tk.StringVar(
            value=f"Punkt {len(self.point_features) + 1}"
        )

        ttk.Entry(
            frame,
            textvariable=self.point_name
        ).pack(fill="x", pady=5)

        ttk.Label(
            frame,
            text="Wskaz miejsce na mapie."
        ).pack(anchor="w", pady=6)

        ttk.Button(
            frame,
            text="Wskaz punkt na mapie",
            command=lambda: self.set_map_mode("add_point")
        ).pack(fill="x", pady=5)

        ttk.Button(
            frame,
            text="Zakoncz dodawanie",
            command=lambda: self.finish_mode("points")
        ).pack(fill="x")

    # ========================================================
    # 22. ZAPIS PUNKTOW DO SHP
    # ========================================================

    def save_points_dialog(self):

        window = self.open_window(
            "save_points",
            "Zapis warstwy punktowej",
            400,
            190
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=15)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text=f"Liczba punktow: {len(self.point_features)}"
        ).pack(anchor="w")

        ttk.Label(
            frame,
            text="Zapis: EPSG:4326"
        ).pack(anchor="w", pady=6)

        ttk.Button(
            frame,
            text="Wybierz plik i zapisz SHP",
            command=self.save_points
        ).pack(fill="x", pady=10)

    def save_points(self):
        """Tworzy SHP, SHX, DBF, PRJ i CPG."""

        if not self.point_features:

            messagebox.showinfo(
                "Punkty",
                "Najpierw dodaj punkt."
            )
            return

        filename = filedialog.asksaveasfilename(
            parent=self.root,
            title="Zapisz punkty",
            defaultextension=".shp",
            filetypes=[("Shapefile", "*.shp")]
        )

        if not filename:
            return

        try:
            import shapefile
            from pyproj import CRS

            path = Path(filename).with_suffix(".shp")

            with shapefile.Writer(
                str(path),
                shapeType=shapefile.POINT,
                encoding="utf-8"
            ) as writer:

                writer.field(
                    "ID",
                    "N",
                    size=10,
                    decimal=0
                )

                writer.field(
                    "NAZWA",
                    "C",
                    size=120
                )

                for index, feature in enumerate(
                    self.point_features,
                    1
                ):

                    lon, lat = feature["lonlat"]

                    writer.point(lon, lat)

                    writer.record(
                        index,
                        feature["attrs"]["nazwa"][:120]
                    )

            # Zapis układu wspolrzednych.
            path.with_suffix(".prj").write_text(
                CRS.from_epsg(4326).to_wkt(
                    version="WKT1_ESRI"
                ),
                encoding="utf-8"
            )

            path.with_suffix(".cpg").write_text(
                "UTF-8",
                encoding="ascii"
            )

            messagebox.showinfo(
                "Sukces",
                f"Zapisano {len(self.point_features)} punktow."
            )

        except ImportError:

            messagebox.showerror(
                "Biblioteki",
                "Zainstaluj pyshp i pyproj."
            )

        except Exception as error:

            messagebox.showerror(
                "Zapis SHP",
                str(error)
            )

    # ========================================================
    # 23. POMIAR ODLEGLOSCI
    # ========================================================

    def open_measure(self):

        window = self.open_window(
            "measure",
            "Pomiar odleglosci",
            400,
            210
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=15)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Pomiar odleglosci miedzy punktami"
        ).pack(anchor="w")

        ttk.Label(
            frame,
            text="Kliknij START i wskaz dwa punkty na mapie."
        ).pack(anchor="w", pady=8)

        self.measure_result = tk.StringVar(
            value="Odleglosc: — m"
        )

        ttk.Label(
            frame,
            textvariable=self.measure_result,
            font=("Segoe UI", 13, "bold")
        ).pack(anchor="w", pady=5)

        ttk.Button(
            frame,
            text="START / nowy pomiar",
            command=self.begin_measure
        ).pack(fill="x", pady=4)

        ttk.Button(
            frame,
            text="Zakoncz pomiar",
            command=lambda: self.finish_mode("measure")
        ).pack(fill="x")

    def begin_measure(self):

        self.measure_points.clear()

        self.measure_result.set(
            "Wskaz pierwszy punkt."
        )

        self.set_map_mode("measure")
        self.draw_map()

    def set_map_mode(self, mode):
        """Aktywuje narzedzie kursora."""

        self.mode = mode

        self.canvas.configure(cursor="crosshair")

        self.status.set(
            "Kliknij na mapie, aby wskazac punkt."
        )

    def finish_mode(self, window_key):
        """Wraca do zwyklego przegladania mapy."""

        self.mode = "browse"

        self.canvas.configure(cursor="arrow")

        self.close_window(window_key)

        if window_key == "measure":
            self.measure_points.clear()
            self.draw_map()

        self.status.set("Tryb przegladania mapy.")

    def map_tool_click(self, sx, sy):
        """Obsluguje pomiar albo dodawanie punktu."""

        # Pozycja klikniecia w EPSG:3857.
        wx = (sx - self.ox) / self.scale
        wy = (self.oy - sy) / self.scale

        # Wspolrzedne geograficzne.
        lon, lat = inverse_mercator(wx, wy)

        if self.mode == "add_point":

            name = (
                self.point_name.get().strip()
                if self.point_name
                else ""
            )

            if not name:
                name = f"Punkt {len(self.point_features) + 1}"

            index = len(self.point_features) + 1

            feature = {
                "id": f"POINTS:{index}",
                "layer": "POINTS",
                "lonlat": (lon, lat),
                "attrs": {
                    "nazwa": name,
                    "lon": round(lon, 6),
                    "lat": round(lat, 6)
                },
                "bbox": (wx, wy, wx, wy)
            }

            self.point_features.append(feature)

            self.visible["POINTS"] = True

            self.refresh_layers("POINTS")

            self.status.set(
                f"Dodano punkt: {name}"
            )

            self.point_name.set(
                f"Punkt {len(self.point_features) + 1}"
            )

            self.draw_map()

        elif self.mode == "measure":

            if len(self.measure_points) >= 2:
                self.measure_points.clear()

            self.measure_points.append(
                (wx, wy, lon, lat)
            )

            if len(self.measure_points) == 1:

                self.measure_result.set(
                    "Wskaz drugi punkt."
                )

            else:

                p1, p2 = self.measure_points

                # Odleglosc na elipsoidzie WGS 84.
                try:
                    from pyproj import Geod

                    geod = Geod(ellps="WGS84")

                    _, _, distance = geod.inv(
                        p1[2],
                        p1[3],
                        p2[2],
                        p2[3]
                    )

                except ImportError:

                    # Awaryjnie wzor haversine.
                    lat1 = math.radians(p1[3])
                    lat2 = math.radians(p2[3])

                    dlat = lat2 - lat1

                    dlon = math.radians(
                        p2[2] - p1[2]
                    )

                    a = (
                        math.sin(dlat / 2) ** 2
                        + math.cos(lat1)
                        * math.cos(lat2)
                        * math.sin(dlon / 2) ** 2
                    )

                    distance = (
                        6371008.8
                        * 2
                        * math.asin(min(1, math.sqrt(a)))
                    )

                self.measure_result.set(
                    f"Odleglosc: {distance:.2f} m"
                )

            self.draw_map()

    def draw_measure_points(self):
        """Rysuje punkty pomiarowe i linie pomiedzy nimi."""

        coordinates = []

        for wx, wy, _, _ in self.measure_points:

            x = wx * self.scale + self.ox
            y = -wy * self.scale + self.oy

            coordinates.extend((x, y))

            self.canvas.create_oval(
                x - 5,
                y - 5,
                x + 5,
                y + 5,
                fill="#ffea00",
                outline="black"
            )

        if len(coordinates) == 4:

            self.canvas.create_line(
                *coordinates,
                fill="#ffea00",
                width=3,
                dash=(8, 3)
            )

    # ========================================================
    # 24. ZOOM DO OBIEKTU
    # ========================================================

    def fit_feature_group(self, features):

        if not features:
            return

        x1 = min(f["bbox"][0] for f in features)
        y1 = min(f["bbox"][1] for f in features)

        x2 = max(f["bbox"][2] for f in features)
        y2 = max(f["bbox"][3] for f in features)

        width = max(self.canvas.winfo_width(), 100)
        height = max(self.canvas.winfo_height(), 100)

        self.scale = min(
            0.90 * width / max(x2 - x1, 100),
            0.90 * height / max(y2 - y1, 100)
        )

        self.ox = (
            width / 2 - (x1 + x2) / 2 * self.scale
        )

        self.oy = (
            height / 2 + (y1 + y2) / 2 * self.scale
        )

        self.draw_map()

    def open_zoom_dialog(self):

        window = self.open_window(
            "zoom",
            "Zoom do obiektu",
            480,
            380
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=12)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Wybierz warstwe i obiekt:"
        ).pack(anchor="w")

        keys = self.available_object_layers()

        default_key = (
            self.active_layer
            if self.active_layer in keys
            else "IOP"
        )

        self.zoom_layer = tk.StringVar(
            value=default_key
        )

        combo = ttk.Combobox(
            frame,
            textvariable=self.zoom_layer,
            values=keys,
            state="readonly"
        )

        combo.pack(fill="x", pady=6)

        self.zoom_list = tk.Listbox(
            frame,
            exportselection=False
        )

        self.zoom_list.pack(
            fill="both",
            expand=True,
            pady=6
        )

        combo.bind(
            "<<ComboboxSelected>>",
            lambda event: self.refresh_zoom_list()
        )

        self.zoom_list.bind(
            "<Double-Button-1>",
            lambda event: self.zoom_from_list()
        )

        ttk.Button(
            frame,
            text="Przybliz do wybranego obiektu",
            command=self.zoom_from_list
        ).pack(fill="x")

        self.refresh_zoom_list()

    def refresh_zoom_list(self):

        key = self.zoom_layer.get()

        self.zoom_objects = self.layer_features(key)

        self.zoom_list.delete(0, tk.END)

        for feature in self.zoom_objects[:3000]:

            name = feature.get(
                "attrs",
                {}
            ).get("nazwa", feature["id"])

            self.zoom_list.insert(
                tk.END,
                f"{feature['id']} {name}"
            )

    def zoom_from_list(self):

        selection = self.zoom_list.curselection()

        if not selection:
            return

        feature = self.zoom_objects[selection[0]]

        key = self.zoom_layer.get()

        self.visible[key] = True

        self.refresh_layers(key)

        self.focus_feature(
            feature,
            key,
            zoom=True
        )

    # ========================================================
    # 25. JASNY I CIEMNY TRYB
    # ========================================================

    def open_theme(self):

        window = self.open_window(
            "theme",
            "Tryb wyswietlania",
            390,
            190
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=15)
        frame.pack(fill="both", expand=True)

        choice = tk.StringVar(
            value="dark" if self.dark_mode else "light"
        )

        ttk.Label(
            frame,
            text="Wybierz motyw aplikacji:"
        ).pack(anchor="w", pady=5)

        ttk.Radiobutton(
            frame,
            text="Jasny",
            variable=choice,
            value="light"
        ).pack(anchor="w")

        ttk.Radiobutton(
            frame,
            text="Ciemny",
            variable=choice,
            value="dark"
        ).pack(anchor="w")

        ttk.Button(
            frame,
            text="Zastosuj",
            command=lambda: self.apply_theme(choice.get())
        ).pack(fill="x", pady=8)

    def apply_theme(self, value):

        self.set_theme(value == "dark")
        self.close_window("theme")

    def set_theme(self, dark):
        """Jedna paleta kolorow dla wszystkich elementow aplikacji."""
        self.dark_mode = dark
        bg = "#111827" if dark else "#f3f6fa"
        panel = "#1f2937" if dark else "#ffffff"
        field = "#293548" if dark else "#f8fafc"
        fg = "#f3f4f6" if dark else "#172033"
        muted = "#a5b4c7" if dark else "#64748b"
        border = "#3b4b61" if dark else "#dbe3ee"
        accent = "#3b82f6" if dark else "#2563eb"
        hover = "#2563eb" if dark else "#dbeafe"
        self.root.configure(bg=bg)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=bg, foreground=fg)
        style.configure("TFrame", background=bg)
        style.configure("TLabel", background=bg, foreground=fg)
        style.configure("TLabelframe", background=panel, bordercolor=border, relief="solid")
        style.configure(
            "TLabelframe.Label", background=bg, foreground=muted,
            font=("Segoe UI", 9, "bold")
        )
        style.configure("TButton", background=field, foreground=fg,
                        bordercolor=border, padding=(11, 8), relief="flat")
        style.map("TButton", background=[("active", hover)])
        style.configure("Primary.TButton", background=accent,
                        foreground="#ffffff", bordercolor=accent,
                        font=("Segoe UI", 10, "bold"), padding=(12, 9))
        style.map("Primary.TButton", background=[("active", "#1d4ed8")])
        style.configure("Toolbar.TButton", background=field, foreground=fg,
                        bordercolor=border, padding=(12, 8))
        style.map("Toolbar.TButton", background=[("active", hover)])
        style.configure("TEntry", fieldbackground=field, foreground=fg,
                        bordercolor=border, padding=6)
        style.configure("TCombobox", fieldbackground=field, foreground=fg,
                        bordercolor=border, arrowsize=15, padding=5)
        style.map("TCombobox", fieldbackground=[("readonly", field)],
                  foreground=[("readonly", fg)])
        style.configure("TNotebook", background=bg, borderwidth=0)
        style.configure("TNotebook.Tab", background=field, foreground=muted,
                        padding=(19, 11), font=("Segoe UI", 10, "bold"))
        style.map("TNotebook.Tab", background=[("selected", panel)],
                  foreground=[("selected", accent)])
        style.configure("Header.TFrame", background=panel)
        style.configure("Eyebrow.TLabel", background=panel, foreground=accent,
                        font=("Segoe UI", 9, "bold"))
        style.configure("Title.TLabel", background=panel, foreground=fg,
                        font=("Segoe UI", 19, "bold"))
        style.configure("Subtitle.TLabel", background=panel, foreground=muted,
                        font=("Segoe UI", 9))
        style.configure("Scale.TLabel", background=panel, foreground=fg,
                        font=("Segoe UI", 13, "bold"))
        style.configure("Toolbar.TFrame", background=panel)
        style.configure("Map.TFrame", background=border)
        style.configure("Footer.TFrame", background=panel)
        style.configure("Footer.TLabel", background=panel, foreground=muted)
        style.configure("Coordinates.TLabel", background=panel,
                        foreground=fg, font=("Consolas", 9))
        if hasattr(self, "canvas"):
            self.canvas.configure(bg="#1b2635" if dark else "#eef2f7")
        for item in getattr(self, "tab_canvases", []):
            item.configure(bg=bg)
        if hasattr(self, "layer_list"):
            self.layer_list.configure(bg=field, fg=fg,
                                      selectbackground=accent,
                                      selectforeground="#ffffff")
        if hasattr(self, "legend"):
            self.legend.configure(bg=panel)
            self.draw_legend()
        if hasattr(self, "status"):
            self.schedule_draw()

    # ========================================================
    # 26. EKSPORT MAPY DO PDF
    # ========================================================

    def open_pdf(self):

        window = self.open_window(
            "pdf",
            "Eksport mapy do PDF",
            430,
            220
        )

        if window is None:
            return

        frame = ttk.Frame(window, padding=15)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="Eksport aktualnego widoku mapy"
        ).pack(anchor="w")

        ttk.Label(
            frame,
            text="Format A4 poziomo."
        ).pack(anchor="w", pady=8)

        self.pdf_title = tk.StringVar(
            value="Mapa wskaznika przejezdnosci IOP"
        )

        ttk.Entry(
            frame,
            textvariable=self.pdf_title
        ).pack(fill="x", pady=5)

        ttk.Button(
            frame,
            text="Wybierz miejsce zapisu PDF",
            command=self.export_pdf
        ).pack(fill="x", pady=7)

    def export_pdf(self):
        """
        Eksportuje aktualny widok mapy do PDF.

        Warstwy wektorowe sa rysowane w PDF.
        Podklad wykorzystuje kafelki dostepne
        w lokalnym cache.
        """

        filename = filedialog.asksaveasfilename(
            parent=self.root,
            title="Zapisz mape do PDF",
            defaultextension=".pdf",
            filetypes=[("PDF", "*.pdf")]
        )

        if not filename:
            return

        try:
            from reportlab.pdfgen import canvas as pdfcanvas
            from reportlab.lib.pagesizes import A4, landscape
            from reportlab.lib.colors import HexColor
            from reportlab.lib.utils import ImageReader

            pdf = pdfcanvas.Canvas(
                filename,
                pagesize=landscape(A4)
            )

            page_width, page_height = landscape(A4)

            margin = 28
            map_width = page_width - 2 * margin
            map_height = page_height - 145
            bottom = 80

            screen_width = max(
                1,
                self.canvas.winfo_width()
            )

            screen_height = max(
                1,
                self.canvas.winfo_height()
            )

            kx = map_width / screen_width
            ky = map_height / screen_height

            def screen_xy(x, y):

                return (
                    margin + x * kx,
                    bottom + (screen_height - y) * ky
                )

            title = self.pdf_title.get()

            # Standardowa czcionka PDF.
            pdf.setFont("Helvetica", 14)
            pdf.drawString(
                margin,
                page_height - 40,
                title
            )

            pdf.setFillColor(HexColor("#f2f3f5"))

            pdf.rect(
                margin,
                bottom,
                map_width,
                map_height,
                fill=1,
                stroke=0
            )

            # Przycinamy rysunek do ramki mapy.
            pdf.saveState()

            clip = pdf.beginPath()

            clip.rect(
                margin,
                bottom,
                map_width,
                map_height
            )

            pdf.clipPath(
                clip,
                stroke=0,
                fill=0
            )

            # Rysujemy warstwy od dolu do gory.
            for key in reversed(self.layer_order):

                if not self.visible.get(key, False):
                    continue

                # PODKLAD OPENSTREETMAP
                if key == "OSM" and Image is not None:

                    z = max(
                        0,
                        min(
                            19,
                            round(
                                math.log2(
                                    self.scale * WORLD / 256
                                )
                            )
                        )
                    )

                    n = 2 ** z
                    tile_m = WORLD / n

                    x1 = max(
                        0,
                        math.floor(
                            (-self.ox / self.scale + HALF)
                            / tile_m
                        )
                    )

                    x2 = min(
                        n,
                        math.ceil(
                            (
                                (screen_width - self.ox)
                                / self.scale + HALF
                            ) / tile_m
                        )
                    )

                    y1 = max(
                        0,
                        math.floor(
                            (HALF - self.oy / self.scale)
                            / tile_m
                        )
                    )

                    y2 = min(
                        n,
                        math.ceil(
                            (
                                HALF
                                - (self.oy - screen_height)
                                / self.scale
                            ) / tile_m
                        )
                    )

                    if (x2 - x1) * (y2 - y1) <= 64:

                        for tx in range(x1, x2):

                            for ty in range(y1, y2):

                                path = self.tile_file(
                                    (z, tx, ty)
                                )

                                if not path.exists():
                                    continue

                                wx = -HALF + tx * tile_m
                                wy = HALF - ty * tile_m

                                sx = wx * self.scale + self.ox
                                sy = -wy * self.scale + self.oy

                                px, py = screen_xy(
                                    sx,
                                    sy + tile_m * self.scale
                                )

                                try:

                                    pdf.drawImage(
                                        ImageReader(str(path)),
                                        px,
                                        py,
                                        width=tile_m * self.scale * kx,
                                        height=tile_m * self.scale * ky
                                    )

                                except Exception:
                                    pass

                # WARSTWA IOP
                elif key == "IOP":

                    for feature in self.features:

                        if not self.in_view(feature):
                            continue

                        pdf.setFillColor(
                            HexColor(
                                fill_color(
                                    feature["iop"],
                                    self.style
                                )
                            )
                        )

                        pdf.setStrokeColor(
                            HexColor("#555555")
                        )

                        for ring in feature["rings"]:

                            if not ring:
                                continue

                            path = pdf.beginPath()

                            first_x, first_y = ring[0]

                            sx = (
                                first_x * self.scale
                                + self.ox
                            )

                            sy = (
                                -first_y * self.scale
                                + self.oy
                            )

                            px, py = screen_xy(sx, sy)

                            path.moveTo(px, py)

                            for x, y in ring[1:]:

                                sx = x * self.scale + self.ox
                                sy = -y * self.scale + self.oy

                                px, py = screen_xy(sx, sy)

                                path.lineTo(px, py)

                            path.close()

                            pdf.saveState()

                            if hasattr(pdf, "setFillAlpha"):
                                pdf.setFillAlpha(0.55)

                            pdf.drawPath(
                                path,
                                fill=1,
                                stroke=1
                            )

                            pdf.restoreState()

                # NOWE PUNKTY
                elif key == "POINTS":

                    self.pdf_points(
                        pdf,
                        self.point_features,
                        "#0069cc",
                        screen_xy
                    )

                # WARSTWY SHP
                else:

                    layer = self.shp_layers[key]

                    if layer["type"] == "point":

                        self.pdf_points(
                            pdf,
                            layer["features"],
                            "#ed8b25",
                            screen_xy
                        )

                    else:

                        for feature in layer["features"]:

                            if not self.in_view(feature):
                                continue

                            for part in feature["parts"]:

                                if len(part) < 2:
                                    continue

                                path = pdf.beginPath()

                                for i, (x, y) in enumerate(part):

                                    sx = x * self.scale + self.ox
                                    sy = -y * self.scale + self.oy

                                    px, py = screen_xy(sx, sy)

                                    if i == 0:
                                        path.moveTo(px, py)
                                    else:
                                        path.lineTo(px, py)

                                if layer["type"] == "polygon":

                                    path.close()

                                    pdf.setFillColor(
                                        HexColor("#69b2ff")
                                    )

                                    pdf.saveState()

                                    if hasattr(pdf, "setFillAlpha"):
                                        pdf.setFillAlpha(0.5)

                                    pdf.drawPath(
                                        path,
                                        fill=1,
                                        stroke=1
                                    )

                                    pdf.restoreState()

                                else:

                                    pdf.setStrokeColor(
                                        HexColor("#8c26c9")
                                    )

                                    pdf.drawPath(
                                        path,
                                        fill=0,
                                        stroke=1
                                    )

            pdf.restoreState()

            # Ramka i opis pod mapa.
            pdf.setStrokeColor(
                HexColor("#999999")
            )

            pdf.rect(
                margin,
                bottom,
                map_width,
                map_height,
                fill=0,
                stroke=1
            )

            pdf.setFillColor(
                HexColor("#252525")
            )

            pdf.setFont("Helvetica", 9)

            pdf.drawString(
                margin,
                61,
                self.scale_label.get()
            )

            pdf.drawString(
                margin,
                47,
                f"IOP: {self.style['low']:+.2f} "
                f"do {self.style['high']:+.2f}"
            )

            if self.visible.get("OSM", False):

                pdf.drawRightString(
                    page_width - margin,
                    33,
                    "(c) OpenStreetMap contributors"
                )

            pdf.showPage()
            pdf.save()

            messagebox.showinfo(
                "Eksport PDF",
                "Mapa zostala zapisana."
            )

        except ImportError:

            messagebox.showerror(
                "Biblioteka",
                "Zainstaluj reportlab w PyCharm."
            )

        except Exception as error:

            messagebox.showerror(
                "Eksport PDF",
                str(error)
            )

    def pdf_points(self, pdf, features, color, screen_xy):
        """Rysuje punkty na stronie PDF."""

        from reportlab.lib.colors import HexColor

        pdf.setFillColor(HexColor(color))

        for feature in features:

            if not self.in_view(feature):
                continue

            x, y = feature["bbox"][:2]

            sx = x * self.scale + self.ox
            sy = -y * self.scale + self.oy

            px, py = screen_xy(sx, sy)

            pdf.circle(
                px,
                py,
                3.5,
                fill=1,
                stroke=0
            )

    def in_view(self, feature, width=None, height=None):
        """Obiekt jest widoczny, gdy jego prostokąt przecina ekran."""
        if width is None:
            width = self.canvas.winfo_width()
        if height is None:
            height = self.canvas.winfo_height()
        x1, y1, x2, y2 = feature["bbox"]
        left = x1 * self.scale + self.ox
        right = x2 * self.scale + self.ox
        # Na ekranie oś Y rośnie w dół, a na mapie na północ.
        top = self.oy - y2 * self.scale
        bottom = self.oy - y1 * self.scale
        return left <= width and right >= 0 and top <= height and bottom >= 0

    # ========================================================
    # 27. ZAMKNIECIE APLIKACJI
    # ========================================================

    def close(self):
        """Zatrzymuje pobieranie kafelkow i zamyka program."""

        self.pool.shutdown(
            wait=False,
            cancel_futures=True
        )
        self.root.destroy()


# ============================================================
# 28. URUCHOMIENIE APLIKACJI
# ============================================================

def main():

    root = tk.Tk()

    App(root)

    root.mainloop()


if __name__ == "__main__":
    main()


