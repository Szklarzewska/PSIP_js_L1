"""Etap 2. Mapa PostGIS z podkładem OSM, importem SHP i panelem warstw."""
import json
import math
import os
import queue
import time
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import colorchooser, filedialog, simpledialog
from PIL import Image, ImageTk
from pyproj import CRS

WORLD = 2 * math.pi * 6378137
HALF = WORLD / 2
CACHE_DIR = Path.home() / ".psip_h3_osm_cache"
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

from pyproj import Geod, Transformer
import tkinter as tk
from tkinter import ttk, messagebox


# ============================================================
# KONFIGURACJA
# ============================================================

RESOLUTIONS = {
    "H3-7": 7,
    "H3-8": 8,
    "H3-9": 9,
}

BACKGROUND = "#f1f3f5"
BORDER_COLOR = "#777777"


# ============================================================
# KOLORY WSKAZNIKA IOP
# ============================================================

def iop_color(value, low, high, negative, positive):
    """Zero jest białe. W stronę granicy zakresu kolor staje się mocniejszy."""
    if value is None:
        return "#aaaaaa"
    color = positive
    fraction = value / high
    if value < 0:
        color = negative
        fraction = value / low
    fraction = min(fraction, 1)
    rgb = []
    for start in (1, 3, 5):
        channel = int(color[start:start + 2], 16)
        rgb.append(round(255 + fraction * (channel - 255)))
    return "#{:02x}{:02x}{:02x}".format(*rgb)


def get_polygons(geometry):
    """
    Zwraca zewnetrzne pierscienie polygonow.
    Obsluguje Polygon i MultiPolygon.

    W obecnej wizualizacji nie rysujemy otworow
    wewnetrznych polygonow.
    """

    if geometry["type"] == "Polygon":
        return [geometry["coordinates"][0]]

    if geometry["type"] == "MultiPolygon":
        return [
            polygon[0]
            for polygon in geometry["coordinates"]
        ]

    return []


# ============================================================
# APLIKACJA TKINTER
# ============================================================

class IOPApplication:

    def __init__(self, root):

        self.root = root
        self.root.title(
            "Analiza przejezdnosci terenu - BDOT10k / H3"
        )
        self.root.geometry("1300x800")
        self.root.minsize(900, 600)

        self.features = []
        self.item_lookup = {}

        self.scale = 1.0
        self.offset_x = 0.0
        self.offset_y = 0.0

        self.drag_start = None
        self.last_mouse = None
        self.dragged = False

        self.selected_id = None

        # Mapa pracuje w metrach, odczyt kursora podajemy w stopniach.
        self.to_lonlat = Transformer.from_crs(3857, 4326, always_xy=True)
        self.geod = Geod(ellps="WGS84")
        self.measuring = False
        self.measure_points = []
        self.style = (-1.0, 1.0, "#ff0000", "#00aa00")
        self.order = ["H3", "OSM"]  # Górny wiersz panelu jest na wierzchu.
        self.visible = {"H3": True, "OSM": True}
        self.imported = {}
        self.tile_pending = set()
        self.tile_queue = queue.Queue()
        self.tile_images = OrderedDict()
        self.tile_photos = []
        self.pool = ThreadPoolExecutor(max_workers=3)
        self.draw_job = None
        self.scale = 256 * 32 / WORLD
        # Początkowy widok Polski w metrach Web Mercator.
        self.offset_x = 450 - 2100000 * self.scale
        self.offset_y = 300 + 6800000 * self.scale
        self.create_interface()
        self.root.after(200, self.check_tiles)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    # ========================================================
    # INTERFEJS
    # ========================================================

    def create_interface(self):

        main = ttk.Frame(self.root, padding=10)
        main.pack(fill="both", expand=True)

        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 10))

        ttk.Label(
            header,
            text="Analiza przejezdnosci terenu",
            font=("Segoe UI", 19, "bold"),
        ).pack(anchor="w")

        ttk.Label(
            header,
            text=(
                "Wizualizacja wskaznika IOP "
                "na siatce heksagonalnej H3"
            ),
        ).pack(anchor="w")

        tools = ttk.Frame(main)
        tools.pack(fill="x", pady=(0, 8))
        for label, action in [
            ("Przybliż do zaznaczenia", self.zoom_selected),
            ("Zmierz odległość", self.start_measure),
            ("Wyloguj", self.logout),
        ]:
            ttk.Button(tools, text=label, command=action).pack(side="left", padx=3)

        content = ttk.Frame(main)
        content.pack(fill="both", expand=True)

        sidebar = ttk.Frame(content, width=280)
        sidebar.pack(side="left", fill="y", padx=(0, 12))
        sidebar.pack_propagate(False)

        tabs = ttk.Notebook(sidebar)
        tabs.pack(fill="both", expand=True)
        data_tab = ttk.Frame(tabs)
        layers_tab = ttk.Frame(tabs, padding=8)
        tabs.add(data_tab, text="Baza i obiekt")
        tabs.add(layers_tab, text="Warstwy")
        self.create_sidebar(data_tab)
        self.create_layers(layers_tab)

        map_area = ttk.Frame(content)
        map_area.pack(side="right", fill="both", expand=True)

        self.canvas = tk.Canvas(
            map_area,
            background=BACKGROUND,
            highlightthickness=1,
            highlightbackground="#cccccc",
        )
        self.canvas.pack(fill="both", expand=True)

        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)

        self.canvas.bind("<MouseWheel>", self.on_zoom)
        self.canvas.bind("<Button-4>", self.on_zoom)
        self.canvas.bind("<Button-5>", self.on_zoom)

        self.coordinates = tk.StringVar(value="EPSG:4326 —")
        self.scale_text = tk.StringVar(value="Skala —")
        ttk.Label(tools, textvariable=self.coordinates).pack(side="left", padx=10)
        ttk.Label(tools, textvariable=self.scale_text).pack(side="right")
        self.canvas.bind("<Motion>", self.show_coordinates)
        self.canvas.bind("<Leave>", lambda event: self.coordinates.set("EPSG:4326 —"))
        self.canvas.bind("<Configure>", lambda event: self.draw_map())

        self.status = tk.StringVar(
            value="Gotowe. Polacz sie z baza danych."
        )

        ttk.Label(
            main,
            textvariable=self.status,
            anchor="w",
            padding=(5, 8),
        ).pack(fill="x")

    # ========================================================
    # PANEL BOCZNY
    # ========================================================

    def create_sidebar(self, parent):

        db_frame = ttk.LabelFrame(
            parent,
            text="Polaczenie z PostGIS",
            padding=10,
        )
        db_frame.pack(fill="x", pady=(0, 12))

        self.host = tk.StringVar(value="localhost")
        self.port = tk.StringVar(value="5444")
        self.database = tk.StringVar(value="psip")
        self.username = tk.StringVar(value="psip")
        self.password = tk.StringVar()

        fields = [
            ("Host", self.host),
            ("Port", self.port),
            ("Baza", self.database),
            ("Uzytkownik", self.username),
        ]

        for label, variable in fields:

            ttk.Label(
                db_frame,
                text=label,
            ).pack(anchor="w")

            ttk.Entry(
                db_frame,
                textvariable=variable,
            ).pack(fill="x", pady=(0, 6))

        ttk.Label(
            db_frame,
            text="Haslo",
        ).pack(anchor="w")

        ttk.Entry(
            db_frame,
            textvariable=self.password,
            show="*",
        ).pack(fill="x", pady=(0, 5))

        selection_frame = ttk.LabelFrame(
            parent,
            text="Rozdzielczosc H3",
            padding=10,
        )
        selection_frame.pack(fill="x", pady=(0, 12))

        self.resolution = tk.StringVar(value="H3-7")

        self.resolution_box = ttk.Combobox(
            selection_frame,
            textvariable=self.resolution,
            values=list(RESOLUTIONS),
            state="readonly",
        )
        self.resolution_box.pack(fill="x", pady=(0, 8))

        ttk.Button(
            selection_frame,
            text="Wczytaj wyniki",
            command=self.load_data,
        ).pack(fill="x")

        ttk.Button(
            selection_frame,
            text="Dopasuj mape",
            command=self.fit_map,
        ).pack(fill="x", pady=(8, 0))


        self.create_details(parent)

    # ========================================================
    # LEGENDA
    # ========================================================

    def create_layers(self, parent):
        self.layers_box = tk.Listbox(parent, height=8, exportselection=False)
        self.layers_box.pack(fill="x")
        row = ttk.Frame(parent)
        row.pack(fill="x")
        for label, action in [("Pokaż/ukryj", self.toggle_layer),
                              ("↑", lambda: self.move_layer(-1)),
                              ("↓", lambda: self.move_layer(1))]:
            ttk.Button(row, text=label, width=9, command=action).pack(side="left")
        ttk.Button(parent, text="Wczytaj SHP", command=self.choose_shp).pack(fill="x", pady=6)
        ttk.Button(parent, text="Styl IOP", command=self.edit_style).pack(fill="x")
        ttk.Label(parent, text="Legenda", font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=6)
        self.legend = tk.Canvas(parent, height=46, highlightthickness=0)
        self.legend.pack(fill="x")
        self.symbols = tk.StringVar()
        ttk.Label(parent, textvariable=self.symbols, wraplength=235).pack(anchor="w")
        self.refresh_layers("H3")

    def refresh_layers(self, selected):
        self.layers_box.delete(0, "end")
        symbols = []
        for key in self.order:
            mark = "✓" if self.visible[key] else "–"
            self.layers_box.insert("end", f"{mark}  {key}")
            if not self.visible[key]:
                continue
            if key == "OSM":
                symbols.append("OSM — podkład rastrowy")
            elif key == "H3":
                symbols.append("H3 — kolor komórki oznacza IOP; szary = brak danych")
            else:
                symbols.append(f'{key} — {self.imported[key]["symbol"]}')
        self.layers_box.selection_set(self.order.index(selected))
        self.symbols.set("\n".join(symbols))
        self.legend.delete("all")
        if self.visible["H3"]:
            low, high = self.style[:2]
            for x in range(201):
                value = low + (high - low) * x / 200
                self.legend.create_line(x+8, 3, x+8, 17, fill=iop_color(value, *self.style))
            for x, label, anchor in [(8, low, "w"), (208, high, "e")]:
                self.legend.create_text(x, 30, text=f"{label:g}", anchor=anchor)

    def toggle_layer(self):
        selection = self.layers_box.curselection()
        if selection:
            key = self.order[selection[0]]
            self.visible[key] = not self.visible[key]
            self.refresh_layers(key)
            self.draw_map()

    def move_layer(self, direction):
        selection = self.layers_box.curselection()
        if not selection:
            return
        old = selection[0]
        new = old + direction
        if 0 <= new < len(self.order):
            key = self.order.pop(old)
            self.order.insert(new, key)
            self.refresh_layers(key)
            self.draw_map()

    def edit_style(self):
        low, high, negative, positive = self.style
        low = simpledialog.askstring("Styl IOP", "Dolna granica:", initialvalue=str(low))
        if low is None:
            return
        high = simpledialog.askstring("Styl IOP", "Górna granica:", initialvalue=str(high))
        if high is None:
            return
        try:
            low = float(low.replace(",", "."))
            high = float(high.replace(",", "."))
        except ValueError:
            messagebox.showerror("Styl IOP", "Wpisz granice jako liczby, np. -0,5 i 0,5.")
            return
        if not (math.isfinite(low) and math.isfinite(high) and low < 0 < high):
            messagebox.showerror("Styl IOP", "Zakres musi obejmować zero między dwiema skończonymi granicami.")
            return
        negative = colorchooser.askcolor(negative, title="Kolor dla dolnej granicy")[1]
        if not negative:
            return
        positive = colorchooser.askcolor(positive, title="Kolor dla górnej granicy")[1]
        if positive:
            self.style = (low, high, negative, positive)
            self.refresh_layers("H3")
            self.draw_map()

    def choose_shp(self):
        name = filedialog.askopenfilename(filetypes=[("Shapefile", "*.shp")])
        if not name:
            return
        path = Path(name)
        try:
            prj = path.with_suffix(".prj")
            if prj.exists():
                crs = CRS.from_wkt(prj.read_text(encoding="utf-8-sig"))
            else:
                crs = simpledialog.askstring("Układ warstwy", "Brak .prj. Podaj znany kod EPSG:")
                if not crs:
                    return
            self.load_shp(path, crs)
        except Exception as error:
            messagebox.showerror("Import SHP", str(error))

    def load_shp(self, path, crs):
        try:
            import shapefile
        except ImportError as error:
            raise ValueError("Do importu SHP zainstaluj pyshp w środowisku projektu.") from error
        transform = Transformer.from_crs(crs, 3857, always_xy=True)
        parts = []
        # SHP przechowuje także linie wieloczęściowe i osobne pierścienie granic.
        with shapefile.Reader(str(path)) as reader:
            shape_type = reader.shapeType % 10
            if shape_type not in (1, 3, 5, 8):
                raise ValueError("Obsługiwane geometrie: punkty, linie i poligony.")
            for shape in reader.iterShapes():
                if not shape.points:
                    continue
                points = list(transform.itransform(shape.points, errcheck=True))
                starts = list(shape.parts) or [0]
                ends = starts[1:] + [len(points)]
                for start, end in zip(starts, ends):
                    if end > start:
                        parts.append(points[start:end])
        if not parts:
            raise ValueError("Plik nie zawiera geometrii.")
        bounds = (min(x for part in parts for x, y in part), min(y for part in parts for x, y in part),
                  max(x for part in parts for x, y in part), max(y for part in parts for x, y in part))
        key = path.name
        suffix = 2
        while key in self.order:
            key = f"{path.name} ({suffix})"
            suffix += 1
        symbols = {1:"fioletowe punkty", 8:"fioletowe punkty", 3:"fioletowe linie", 5:"fioletowe granice poligonów"}
        self.imported[key] = dict(parts=parts, kind=shape_type, bounds=bounds, symbol=symbols[shape_type])
        self.order.insert(0, key)
        self.visible[key] = True
        self.refresh_layers(key)
        self.fit_bounds(bounds)
        self.status.set(f"Wczytano {key}")

    def draw_imported(self, key):
        layer = self.imported[key]
        for part in layer["parts"]:
            coords = []
            for x, y in part:
                sx, sy = self.world_to_screen(x, y)
                if layer["kind"] in (1, 8):
                    self.canvas.create_oval(sx-3, sy-3, sx+3, sy+3, fill="#7027ae", outline="")
                else:
                    coords.extend((sx, sy))
            if len(coords) >= 4:
                self.canvas.create_line(coords, fill="#7027ae", width=2)


    def create_details(self, parent):

        frame = ttk.LabelFrame(
            parent,
            text="Wybrany heksagon",
            padding=10,
        )
        frame.pack(fill="x")

        self.details = tk.StringVar(
            value="Kliknij heksagon na mapie."
        )

        ttk.Label(
            frame,
            textvariable=self.details,
            justify="left",
            wraplength=240,
        ).pack(anchor="w")

    # ========================================================
    # POBRANIE DANYCH Z POSTGIS
    # ========================================================

    def load_data(self):

        try:
            import psycopg2
        except ImportError:
            messagebox.showerror(
                "Brak biblioteki",
                "Zainstaluj biblioteke psycopg2-binary "
                "w interpreterze Python uzywanym "
                "przez PyCharm.",
            )
            return

        resolution = RESOLUTIONS[self.resolution.get()]
        table = f"grid.h3_r{resolution}"

        self.status.set(
            f"Wczytywanie danych H3-{resolution}..."
        )
        self.root.update_idletasks()

        connection = None

        try:
            connection = psycopg2.connect(
                host=self.host.get().strip(),
                port=int(self.port.get()),
                dbname=self.database.get().strip(),
                user=self.username.get().strip(),
                password=self.password.get(),
                connect_timeout=10,
            )

            # Baza danych tylko do odczytu.
            connection.set_session(
                readonly=True,
                autocommit=True,
            )

            with connection.cursor() as cursor:

                cursor.execute(f"""
                    SELECT
                        h3_id,
                        wsp_iop_norm,
                        liczba_klas_iop,
                        ST_AsGeoJSON(
                            ST_Transform(geom, 3857),
                            3
                        )
                    FROM {table}
                    ORDER BY h3_id
                """)

                rows = cursor.fetchall()

        except Exception as error:

            messagebox.showerror(
                "Blad PostGIS",
                str(error),
            )

            self.status.set(
                "Nie udalo sie wczytac danych."
            )
            return

        finally:
            if connection is not None:
                connection.close()

        features = []

        for h3_id, iop, classes, geom_json in rows:

            if geom_json is None:
                continue

            geometry = json.loads(geom_json)
            polygons = get_polygons(geometry)

            if not polygons:
                continue

            points = [
                (float(x), float(y))
                for polygon in polygons
                for x, y in polygon
            ]

            if not points:
                continue

            xs = [point[0] for point in points]
            ys = [point[1] for point in points]

            features.append({
                "id": str(h3_id),
                "iop": float(iop) if iop is not None else None,
                "classes": classes,
                "polygons": polygons,
                "bbox": (
                    min(xs), min(ys),
                    max(xs), max(ys),
                ),
            })

        self.measuring = False
        self.measure_points.clear()
        self.features = features
        self.selected_id = None

        self.details.set(
            "Kliknij heksagon na mapie."
        )

        self.status.set(
            f"Wczytano {len(features)} heksagonow "
            f"dla H3-{resolution}."
        )

        self.fit_map()

    # ========================================================
    # DOPASOWANIE MAPY
    # ========================================================

    def fit_map(self):

        boxes = [feature["bbox"] for feature in self.features]
        boxes.extend(layer["bounds"] for layer in self.imported.values())
        if not boxes:
            self.draw_map()
            return
        bounds = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                  max(b[2] for b in boxes), max(b[3] for b in boxes))
        self.fit_bounds(bounds)

    def zoom_selected(self):
        for feature in self.features:
            if feature["id"] == self.selected_id:
                self.fit_bounds(feature["bbox"])
                return
        self.status.set("Najpierw kliknij heksagon.")

    def fit_bounds(self, bounds):
        """Ten sam rachunek dopasowuje jeden heksagon lub całą warstwę."""
        min_x, min_y, max_x, max_y = bounds
        width = max(self.canvas.winfo_width(), 100)
        height = max(self.canvas.winfo_height(), 100)

        span_x = max(max_x - min_x, 1)
        span_y = max(max_y - min_y, 1)

        self.scale = min(
            width * 0.90 / span_x,
            height * 0.90 / span_y,
        )

        center_x = (min_x + max_x) / 2
        center_y = (min_y + max_y) / 2

        self.offset_x = (
            width / 2 - center_x * self.scale
        )
        self.offset_y = (
            height / 2 + center_y * self.scale
        )

        self.draw_map()

    # ========================================================
    # PRZEKSZTALCENIE WSPOLRZEDNYCH
    # ========================================================

    def world_to_screen(self, x, y):

        screen_x = x * self.scale + self.offset_x
        screen_y = -y * self.scale + self.offset_y

        return screen_x, screen_y

    # ========================================================
    # RYSOWANIE MAPY
    # ========================================================

    def draw_map(self):

        self.canvas.delete("all")
        self.item_lookup = {}

        self.tile_photos.clear()
        for key in reversed(self.order):
            if self.visible[key]:
                if key == "OSM":
                    self.draw_osm()
                elif key == "H3":
                    self.draw_hexagons()
                else:
                    self.draw_imported(key)
        self.draw_measurement()
        if self.visible["OSM"]:
            self.canvas.create_text(6, self.canvas.winfo_height()-6, anchor="sw",
                                    text="© OpenStreetMap contributors", fill="#111111")

        # Skala to stosunek metrów na mapie do metrów na monitorze.
        pixels_per_metre = self.root.winfo_fpixels("1i") / 0.0254
        _, center_y = self.world_point(0, self.canvas.winfo_height()/2)
        _, latitude = self.to_lonlat.transform(0, center_y)
        denominator = round(pixels_per_metre * math.cos(math.radians(latitude)) / self.scale)
        self.scale_text.set(f"Skala ok. 1:{denominator:,}".replace(",", " "))

    def draw_hexagons(self):
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()

        for feature in self.features:

            min_x, min_y, max_x, max_y = feature["bbox"]

            sx1, sy1 = self.world_to_screen(
                min_x, max_y
            )
            sx2, sy2 = self.world_to_screen(
                max_x, min_y
            )

            # Pomijamy obiekty poza aktualnym widokiem.
            if (
                sx2 < 0 or sx1 > width
                or sy2 < 0 or sy1 > height
            ):
                continue

            fill = iop_color(feature["iop"], *self.style)

            selected = (
                feature["id"] == self.selected_id
            )

            for polygon in feature["polygons"]:

                coords = []

                for x, y in polygon:
                    sx, sy = self.world_to_screen(x, y)
                    coords.extend((sx, sy))

                if len(coords) < 6:
                    continue

                item_id = self.canvas.create_polygon(
                    coords,
                    fill=fill,
                    outline=(
                        "#111111"
                        if selected
                        else BORDER_COLOR
                    ),
                    width=3 if selected else 0.4,
                    tags=("hex",),
                )

                self.item_lookup[item_id] = feature

    def draw_measurement(self):
        screen_points = []
        for x, y in self.measure_points:
            sx, sy = self.world_to_screen(x, y)
            screen_points.extend((sx, sy))
            self.canvas.create_oval(sx-4, sy-4, sx+4, sy+4, fill="navy")
        if len(screen_points) == 4:
            self.canvas.create_line(*screen_points, fill="navy", width=2)

    # ========================================================
    # WYBIERANIE HEKSAGONU
    # ========================================================

    def select_hexagon(self, x, y):

        items = self.canvas.find_overlapping(
            x, y, x, y
        )

        for item_id in reversed(items):

            if "basemap" in self.canvas.gettags(item_id):
                return
            feature = self.item_lookup.get(item_id)

            if feature is None:
                continue

            self.selected_id = feature["id"]

            iop = feature["iop"]

            if iop is None:
                iop_text = "brak danych"
            else:
                iop_text = f"{iop:+.2f}"

            self.details.set(
                f"H3 ID: {feature['id']}\n"
                f"IOP: {iop_text}\n"
                f"Liczba klas BDOT10k: "
                f"{feature['classes']}"
            )

            self.draw_map()
            return

    # ========================================================
    # PRZESUWANIE MAPY
    # ========================================================

    def world_point(self, sx, sy):
        # Odwracamy przesunięcie i skalowanie zastosowane w world_to_screen.
        return (sx - self.offset_x) / self.scale, (self.offset_y - sy) / self.scale

    def show_coordinates(self, event):
        x, y = self.world_point(event.x, event.y)
        lon, lat = self.to_lonlat.transform(x, y)
        self.coordinates.set(f"EPSG:4326   lon {lon:.5f}°   lat {lat:.5f}°")

    def start_measure(self):
        self.measuring = True
        self.measure_points.clear()
        self.status.set("Kliknij początek odcinka.")
        self.draw_map()

    def measure_click(self, sx, sy):
        self.measure_points.append(self.world_point(sx, sy))
        if len(self.measure_points) == 1:
            self.status.set("Kliknij koniec odcinka.")
        else:
            start, end = self.measure_points
            lon1, lat1 = self.to_lonlat.transform(*start)
            lon2, lat2 = self.to_lonlat.transform(*end)
            # Geod.inv zwraca dwa azymuty i odległość na elipsoidzie w metrach.
            _, _, distance = self.geod.inv(lon1, lat1, lon2, lat2)
            self.status.set(f"Odległość: {distance:.2f} m")
            self.measuring = False
        self.draw_map()

    def logout(self):
        # Połączenie SQL zamykamy po odczycie. Tutaj czyścimy dane sesji okna.
        self.features.clear()
        self.selected_id = None
        self.password.set("")
        self.measuring = False
        self.measure_points.clear()
        self.coordinates.set("EPSG:4326 —")
        self.details.set("Kliknij heksagon na mapie.")
        self.status.set("Wylogowano.")
        self.draw_map()

    def tile_file(self, key):
        z, x, y = key
        return CACHE_DIR / str(z) / str(x) / f"{y}.png"

    def request_tile(self, key):
        # Tylko główny wątek aktualizuje listę oczekujących kafelków.
        if key not in self.tile_pending:
            self.tile_pending.add(key)
            self.pool.submit(self.download_tile, key)

    def download_tile(self, key):
        path = self.tile_file(key)
        temp = None
        try:
            import tempfile
            z, x, y = key
            request = urllib.request.Request(OSM_URL.format(z=z, x=x, y=y),
                                             headers={"User-Agent": "PSIP-H3-Geoportal/2.0"})
            with urllib.request.urlopen(request, timeout=6) as response:
                data = response.read()
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                temp = Path(file.name)
                file.write(data)
            with Image.open(temp) as image:
                image.verify()
            temp.replace(path)
            success = True
        except (OSError, ValueError):
            success = False
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        self.tile_queue.put((key, success))

    def check_tiles(self):
        changed = False
        while not self.tile_queue.empty():
            key, success = self.tile_queue.get_nowait()
            if success:
                self.tile_pending.discard(key)
                changed = True
            else:
                # Podczas przerwy sieciowej ograniczamy ponowne próby.
                self.root.after(60000, self.tile_pending.discard, key)
        if changed and self.visible["OSM"]:
            self.schedule_draw()
        self.root.after(200, self.check_tiles)

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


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

        left = (-self.offset_x / self.scale + HALF) / tile_m
        right = ((width - self.offset_x) / self.scale + HALF) / tile_m

        top = (HALF - self.offset_y / self.scale) / tile_m
        bottom = (
            HALF - (self.offset_y - height) / self.scale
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

                    sx = wx * self.scale + self.offset_x
                    sy = -wy * self.scale + self.offset_y

                    self.canvas.create_image(
                        sx,
                        sy,
                        image=photo,
                        tags=("basemap",),
                        anchor="nw"
                    )

                except (OSError, ValueError):
                    self.request_tile(key)

    def schedule_draw(self):

        if self.draw_job is None:
            self.draw_job = self.root.after(
                100,
                self.deferred_draw
            )

    def deferred_draw(self):

        self.draw_job = None
        self.draw_map()

    def on_press(self, event):

        self.drag_start = (event.x, event.y)
        self.last_mouse = (event.x, event.y)
        self.dragged = False

    def on_drag(self, event):

        if self.last_mouse is None:
            return

        last_x, last_y = self.last_mouse

        dx = event.x - last_x
        dy = event.y - last_y

        if self.drag_start is not None:
            start_x, start_y = self.drag_start

            if (
                abs(event.x - start_x) > 4
                or abs(event.y - start_y) > 4
            ):
                self.dragged = True

        self.offset_x += dx
        self.offset_y += dy

        self.canvas.move("all", dx, dy)

        self.last_mouse = (event.x, event.y)

    def on_release(self, event):

        if self.dragged:
            self.draw_map()
        elif self.measuring:
            self.measure_click(event.x, event.y)
        else:
            self.select_hexagon(event.x, event.y)

        self.drag_start = None
        self.last_mouse = None
        self.dragged = False

    # ========================================================
    # PRZYBLIZANIE I ODDALANIE
    # ========================================================

    def on_zoom(self, event):

        if getattr(event, "num", None) == 4:
            factor = 1.2

        elif getattr(event, "num", None) == 5:
            factor = 1 / 1.2

        elif event.delta > 0:
            factor = 1.2

        else:
            factor = 1 / 1.2

        new_scale = self.scale * factor

        if not 256 / WORLD <= new_scale <= 256 * 2**19 / WORLD:
            return

        # Zachowujemy pozycje kursora podczas zoomu.

        self.offset_x = (
            event.x
            - (event.x - self.offset_x) * factor
        )

        self.offset_y = (
            event.y
            - (event.y - self.offset_y) * factor
        )

        self.scale = new_scale

        self.draw_map()


# ============================================================
# START APLIKACJI
# ============================================================

def main():

    root = tk.Tk()
    IOPApplication(root)
    root.mainloop()


if __name__ == "__main__":
    main()
