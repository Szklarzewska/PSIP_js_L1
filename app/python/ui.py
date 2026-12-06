"""Etap 3. Mapa PostGIS z podkładem OSM, importem SHP i panelem warstw."""
# Import danych z oddzielnego modułu projektu.
from iop_weights import WAGI_IVRF
# Pillow udostępnia narzędzia do tworzenia i edycji obrazów.
from PIL import ImageDraw
# Moduły standardowe Pythona: wyrażenia regularne, JSON, matematyka, system i kolejki.
import re
import json
import math
import os
import queue
import time
# Obsługa żądań HTTP do serwera kafelków.
import urllib.request
# OrderedDict pozwala zachować i zmieniać kolejność wpisów słownika.
from collections import OrderedDict
# Pula wątków umożliwia wykonywanie zadań poza głównym wątkiem GUI.
from concurrent.futures import ThreadPoolExecutor
# Path reprezentuje ścieżki do plików i katalogów.
from pathlib import Path
# Gotowe okna dialogowe Tkinter do wyboru kolorów, plików i wpisywania tekstu.
from tkinter import colorchooser, filedialog, simpledialog
# Image obsługuje obrazy, a ImageTk pozwala wyświetlać je w Tkinter.
from PIL import Image, ImageTk
# CRS reprezentuje układ odniesienia współrzędnych.
from pyproj import CRS

# Stałe określające rozmiar świata w Web Mercator i jego połowę.
WORLD = 2 * math.pi * 6378137
HALF = WORLD / 2
# Ścieżka lokalnej pamięci podręcznej oraz szablon adresu URL kafelka.
CACHE_DIR = Path.home() / ".psip_h3_osm_cache"
OSM_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

# Geod obsługuje obliczenia geodezyjne, Transformer zmienia układy współrzędnych.
from pyproj import Geod, Transformer
# Import Tkinter oraz zestawu widżetów ttk i okien komunikatów.
import tkinter as tk
from tkinter import ttk, messagebox


# ============================================================
# KONFIGURACJA
# ============================================================

# Słownik: tekst widoczny na liście rozwijanej jako klucz, liczba jako wartość.
RESOLUTIONS = {
    "H3-7": 7,
    "H3-8": 8,
    "H3-9": 9,
}

# Domyślne kody kolorów tła i obramowania w zapisie HEX.
BACKGROUND = "#f1f3f5"
BORDER_COLOR = "#777777"


# ============================================================
# KOLORY WSKAZNIKA IOP
# ============================================================

# Funkcja zwraca tekstowy kod koloru; argumenty określają wartość, granice i kolory.
def iop_color(value, low, high, negative, positive):
    """Zero jest białe. W stronę granicy zakresu kolor staje się mocniejszy."""
    # None oznacza brak wartości, dlatego stosowany jest osobny kod koloru.
    if value is None:
        return "#aaaaaa"
    # Ustaw domyślne wartości zmiennych lokalnych.
    color = positive
    fraction = value / high
    if value < 0:
        color = negative
        fraction = value / low
    # Ogranicz górną wartość współczynnika do 1.
    fraction = min(fraction, 1)
    # Lista przechowuje trzy składowe koloru RGB.
    rgb = []
    # Indeksy 1, 3 i 5 wskazują początki dwuznakowych składowych w kodzie HEX.
    for start in (1, 3, 5):
        # Wytnij dwa znaki i zamień zapis szesnastkowy na liczbę całkowitą.
        channel = int(color[start:start + 2], 16)
        # Dodaj zaokrągloną wartość składowej do listy.
        rgb.append(round(255 + fraction * (channel - 255)))
    # Gwiazdka rozpakowuje listę na argumenty format(); 02x oznacza dwucyfrowy zapis HEX.
    return "#{:02x}{:02x}{:02x}".format(*rgb)


# Funkcja pomocnicza przyjmująca słownik geometrii i zwracająca listę pierścieni.
def get_polygons(geometry):
    """
    Zwraca zewnetrzne pierscienie polygonow.
    Obsluguje Polygon i MultiPolygon.

    W obecnej wizualizacji nie rysujemy otworow
    wewnetrznych polygonow.
    """

    # Sprawdź typ geometrii zapisany pod kluczem type.
    if geometry["type"] == "Polygon":
        # Pierwszy element coordinates jest pierścieniem zewnętrznym poligonu.
        return [geometry["coordinates"][0]]

    # Dla MultiPolygon przejdź przez listę poligonów.
    if geometry["type"] == "MultiPolygon":
        return [
            polygon[0]
            for polygon in geometry["coordinates"]
        ]

    # Dla pozostałych typów zwróć pustą listę.
    return []


# ============================================================
# APLIKACJA TKINTER
# ============================================================

# Klasa grupuje stan aplikacji i metody obsługujące jej interfejs.
class IOPApplication:

    # Konstruktor jest uruchamiany przy tworzeniu obiektu; root to główne okno Tkinter.
    def __init__(self, root):

        # Zachowaj referencję do okna i skonfiguruj jego tytuł oraz wymiary.
        self.root = root
        self.root.title(
            "Analiza przejezdnosci terenu - BDOT10k / H3"
        )
        self.root.geometry("1300x800")
        self.root.minsize(900, 600)

        # Początkowo lista danych i słownik powiązań elementów Canvas są puste.
        self.features = []
        self.item_lookup = {}

        # Początkowe wartości skali i przesunięć w dwóch osiach.
        self.scale = 1.0
        self.offset_x = 0.0
        self.offset_y = 0.0

        # Atrybuty przechowujące stan przeciągania i pozycje kursora.
        self.drag_start = None
        self.last_mouse = None
        self.dragged = False

        # Brak zaznaczenia jest reprezentowany przez None.
        self.selected_id = None

        # Mapa pracuje w metrach, odczyt kursora podajemy w stopniach.
        # always_xy wymusza kolejność X, Y, a dla EPSG:4326 długość i szerokość.
        self.to_lonlat = Transformer.from_crs(3857, 4326, always_xy=True)
        # Obiekt Geod wykorzystuje elipsoidę WGS84.
        self.geod = Geod(ellps="WGS84")
        # Flaga trybu pomiaru i pusta lista punktów.
        self.measuring = False
        self.measure_points = []
        # Krotka zawiera dwie liczby i dwa tekstowe kody kolorów.
        self.style = (-1.0, 1.0, "#ff0000", "#00aa00")
        # Lista określa kolejność, słownik visible przechowuje stan widoczności.
        self.order = ["H3", "OSM"]  # Górny wiersz panelu jest na wierzchu.
        self.visible = {"H3": True, "OSM": True}
        # Pusty słownik na dane importowane do aplikacji.
        self.imported = {}
        # Wyrażenie słownikowe pobiera klucz i wartość z kolejnych krotek.
        self.default_weights = {row[0]: float(row[1]) for row in WAGI_IVRF}
        # copy() tworzy odrębny słownik, aby nie modyfikować oryginalnego przez alias.
        self.weights = self.default_weights.copy()
        # Listy i flagi opisujące bieżący stan interfejsu.
        self.points = []
        self.adding_point = False
        self.dark = False
        self.matches = []
        # Dodaj nowy klucz do słownika i wstaw nazwę na początek listy kolejności.
        self.visible["Punkty"] = True
        self.order.insert(0, "Punkty")
        # Zbiór przechowuje unikalne klucze, Queue przekazuje dane między wątkami.
        self.tile_pending = set()
        self.tile_queue = queue.Queue()
        # Uporządkowany słownik i lista referencji do obiektów obrazów.
        self.tile_images = OrderedDict()
        self.tile_photos = []
        # Maksymalnie trzy zadania mogą być wykonywane jednocześnie przez pulę.
        self.pool = ThreadPoolExecutor(max_workers=3)
        # None oznacza, że nie zaplanowano zadania odrysowania.
        self.draw_job = None
        self.scale = 256 * 32 / WORLD
        # Początkowy widok Polski w metrach Web Mercator.
        self.offset_x = 450 - 2100000 * self.scale
        self.offset_y = 300 + 6800000 * self.scale
        # Wywołaj metodę tworzącą widżety interfejsu.
        self.create_interface()
        # after() planuje wywołanie funkcji po określonym czasie w milisekundach.
        self.root.after(200, self.check_tiles)
        # Przypisz metodę obsługi zamykania okna; nie wywołuj jej w tym momencie.
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    # ========================================================
    # INTERFEJS
    # ========================================================

    # Metoda buduje i rozmieszcza widżety głównego okna.
    def create_interface(self):

        # Frame jest kontenerem; padding określa margines wewnętrzny.
        main = ttk.Frame(self.root, padding=10)
        # pack() rozmieszcza widżet, fill określa rozciąganie, expand przydziela wolne miejsce.
        main.pack(fill="both", expand=True)

        # Utwórz osobny kontener nagłówka.
        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 10))

        # Label wyświetla tekst; font zawiera nazwę czcionki, rozmiar i krój.
        ttk.Label(
            header,
            text="Analiza przejezdnosci terenu",
            font=("Segoe UI", 19, "bold"),
        ).pack(anchor="w")

        # Sąsiadujące literały tekstowe Python łączy w jeden napis.
        ttk.Label(
            header,
            text=(
                "Wizualizacja wskaznika IOP "
                "na siatce heksagonalnej H3"
            ),
        ).pack(anchor="w")

        # Utwórz pasek narzędzi.
        tools = ttk.Frame(main)
        tools.pack(fill="x", pady=(0, 8))
        # Rozpakuj każdą dwuelementową krotkę na tekst przycisku i referencję do metody.
        for label, action in [
            ("Przybliż do zaznaczenia", self.zoom_selected),
            ("Zmierz odległość", self.start_measure),
            ("Wyloguj", self.logout),
        ]:
            # command przypisuje metodę do kliknięcia; side i padx określają rozmieszczenie.
            ttk.Button(tools, text=label, command=action).pack(side="left", padx=3)

        # Kontener głównej zawartości zajmuje dostępną przestrzeń okna.
        content = ttk.Frame(main)
        content.pack(fill="both", expand=True)

        # Panel boczny umieść z lewej strony i ustaw jego żądaną szerokość.
        sidebar = ttk.Frame(content, width=280)
        sidebar.pack(side="left", fill="y", padx=(0, 12))
        # Wyłącz automatyczne dopasowywanie rozmiaru panelu do jego dzieci.
        sidebar.pack_propagate(False)

        # Notebook jest kontenerem z zakładkami.
        tabs = ttk.Notebook(sidebar)
        tabs.pack(fill="both", expand=True)
        # Każda zakładka ma własny kontener Frame.
        data_tab = ttk.Frame(tabs)
        layers_tab = ttk.Frame(tabs, padding=8)
        tabs.add(data_tab, text="Baza i obiekt")
        tabs.add(layers_tab, text="Warstwy")
        analysis = ttk.Frame(tabs, padding=6)
        tabs.add(analysis, text="Analiza")
        # Wywołaj metody wypełniające poszczególne zakładki.
        self.create_analysis(analysis)
        self.create_sidebar(data_tab)
        self.create_layers(layers_tab)

        # Kontener po prawej stronie przeznaczony na obszar rysowania.
        map_area = ttk.Frame(content)
        map_area.pack(side="right", fill="both", expand=True)

        # Canvas jest widżetem, na którym można rysować elementy graficzne.
        self.canvas = tk.Canvas(
            map_area,
            background=BACKGROUND,
            highlightthickness=1,
            highlightbackground="#cccccc",
        )
        self.canvas.pack(fill="both", expand=True)

        # bind() wiąże zdarzenie myszy z metodą obsługi, przekazując obiekt event.
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)

        # Obsługa różnych zdarzeń kółka myszy w zależności od systemu.
        self.canvas.bind("<MouseWheel>", self.on_zoom)
        self.canvas.bind("<Button-4>", self.on_zoom)
        self.canvas.bind("<Button-5>", self.on_zoom)

        # StringVar przechowuje tekst powiązany z widżetami etykiet.
        self.coordinates = tk.StringVar(value="EPSG:4326 —")
        self.scale_text = tk.StringVar(value="Skala —")
        # textvariable automatycznie aktualizuje etykietę po zmianie wartości StringVar.
        ttk.Label(tools, textvariable=self.coordinates).pack(side="left", padx=10)
        ttk.Label(tools, textvariable=self.scale_text).pack(side="right")
        # Zdarzenia ruchu kursora, opuszczenia widżetu i zmiany jego konfiguracji.
        self.canvas.bind("<Motion>", self.show_coordinates)
        # lambda definiuje krótką funkcję anonimową wywoływaną podczas zdarzenia.
        self.canvas.bind("<Leave>", lambda event: self.coordinates.set("EPSG:4326 —"))
        self.canvas.bind("<Configure>", lambda event: self.draw_map())

        # Zmienna tekstowa przechowująca komunikat na pasku stanu.
        self.status = tk.StringVar(
            value="Gotowe. Polacz sie z baza danych."
        )

        # Etykieta paska stanu jest powiązana ze zmienną self.status.
        ttk.Label(
            main,
            textvariable=self.status,
            anchor="w",
            padding=(5, 8),
        ).pack(fill="x")

    # ========================================================
    # PANEL BOCZNY
    # ========================================================

    # Metoda tworzy formularz połączenia i kontrolki wyboru danych; parent to kontener nadrzędny.
    def create_sidebar(self, parent):

        # LabelFrame grupuje widżety wewnątrz ramki z podpisem.
        db_frame = ttk.LabelFrame(
            parent,
            text="Polaczenie z PostGIS",
            padding=10,
        )
        db_frame.pack(fill="x", pady=(0, 12))

        # Zmienne StringVar przechowują początkowe wartości pól formularza.
        self.host = tk.StringVar(value="localhost")
        self.port = tk.StringVar(value="5444")
        self.database = tk.StringVar(value="psip")
        self.username = tk.StringVar(value="psip")
        self.password = tk.StringVar()

        # Lista krotek łączy podpis pola z odpowiadającą mu zmienną.
        fields = [
            ("Host", self.host),
            ("Port", self.port),
            ("Baza", self.database),
            ("Uzytkownik", self.username),
        ]

        # Dla każdej krotki utwórz etykietę oraz pole tekstowe Entry.
        for label, variable in fields:

            ttk.Label(
                db_frame,
                text=label,
            ).pack(anchor="w")

            ttk.Entry(
                db_frame,
                textvariable=variable,
            ).pack(fill="x", pady=(0, 6))

        # Hasło ma osobną etykietę i osobne pole tekstowe.
        ttk.Label(
            db_frame,
            text="Haslo",
        ).pack(anchor="w")

        # Parametr show maskuje znaki wpisywane do pola.
        ttk.Entry(
            db_frame,
            textvariable=self.password,
            show="*",
        ).pack(fill="x", pady=(0, 5))

        # Osobna ramka dla kontrolek wyboru.
        selection_frame = ttk.LabelFrame(
            parent,
            text="Rozdzielczosc H3",
            padding=10,
        )
        selection_frame.pack(fill="x", pady=(0, 12))

        # Początkowa wartość zmiennej powiązanej z listą rozwijaną.
        self.resolution = tk.StringVar(value="H3-7")

        # Combobox prezentuje listę dopuszczalnych wartości; readonly blokuje swobodne wpisywanie.
        self.resolution_box = ttk.Combobox(
            selection_frame,
            textvariable=self.resolution,
            values=list(RESOLUTIONS),
            state="readonly",
        )
        self.resolution_box.pack(fill="x", pady=(0, 8))

        # Przyciski otrzymują referencje do metod przez parametr command.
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


        # Utwórz dodatkową sekcję szczegółów we wskazanym kontenerze.
        self.create_details(parent)

    # ========================================================
    # LEGENDA
    # ========================================================

    # Metoda buduje widżety zakładki Analiza w przekazanym kontenerze.
    def create_analysis(self, parent):
        # Lokalna funkcja pomocnicza tworzy Combobox z przekazanej listy values.
        def combo(values):
            box = ttk.Combobox(parent, values=values, state="readonly")
            # current(0) ustawia pierwszy element jako bieżący wybór.
            box.current(0)
            box.pack(fill="x")
            # Zwróć utworzony widżet do miejsca wywołania funkcji.
            return box

        # Utwórz etykietę, listę rozwijaną i zmienną tekstową.
        ttk.Label(parent, text="Klasa BDOT10k i waga IVRF").pack(anchor="w")
        self.class_box = combo(list(self.weights))
        self.weight_text = tk.StringVar()
        # Zdarzenie wyboru elementu listy wywołuje wskazaną metodę.
        self.class_box.bind("<<ComboboxSelected>>", self.show_weight)
        self.show_weight()
        ttk.Entry(parent, textvariable=self.weight_text).pack(fill="x")
        ttk.Button(parent, text="Zastosuj wagę", command=self.apply_weight).pack(fill="x")
        ttk.Button(parent, text="Przywróć wagi domyślne", command=self.reset_weights).pack(fill="x")
        # Utwórz kontrolki formularza wyszukiwania.
        ttk.Label(parent, text="Wyszukaj w heksagonach H3").pack(anchor="w", pady=(8, 0))
        self.field_box = combo(["ID", "IOP", "Liczba klas"])
        self.query = ttk.Entry(parent)
        self.query.pack(fill="x")
        # Naciśnięcie Enter wywołuje metodę przypisaną przez funkcję lambda.
        self.query.bind("<Return>", lambda event: self.search())
        ttk.Button(parent, text="Szukaj", command=self.search).pack(fill="x")
        # Listbox wyświetla listę tekstowych elementów; exportselection=False zachowuje zaznaczenie.
        self.results = tk.Listbox(parent, height=4, exportselection=False)
        self.results.pack(fill="x")
        self.results.bind("<<ListboxSelect>>", self.focus_result)
        # Pętla tworząca kolejne przyciski z listy par tekst–metoda.
        for label, action in [("Dodaj punkt", self.start_point), ("Zapisz punkty SHP", self.save_points),
                              ("Zmień motyw", self.toggle_theme), ("Eksportuj widok do PDF", self.export_pdf)]:
            ttk.Button(parent, text=label, command=action).pack(fill="x", pady=2)

    # Metoda obsługuje aktualizację pola tekstowego; event jest argumentem opcjonalnym.
    def show_weight(self, event=None):
        self.weight_text.set(str(self.weights[self.class_box.get()]))

    # Metoda pobiera tekst z kontrolki i obsługuje sprawdzenie danych wejściowych.
    def apply_weight(self):
        # try obejmuje instrukcje, w których może wystąpić wyjątek.
        try:
            # Zamień przecinek na kropkę i spróbuj przekształcić tekst na float.
            weight = float(self.weight_text.get().replace(",", "."))
            if not -1 <= weight <= 1:
                raise ValueError
        # except przechwytuje ValueError i pozwala wyświetlić komunikat zamiast przerwać GUI.
        except ValueError:
            messagebox.showerror("IVRF", "Wpisz wagę od -1 do 1.")
            return
        self.weights[self.class_box.get()] = weight
        self.update_scores()

    # Metoda przywraca kopię słownika domyślnych wartości.
    def reset_weights(self):
        self.weights = self.default_weights.copy()
        self.show_weight()
        self.update_scores()

    # Metoda przetwarza dane znajdujące się w pamięci obiektu.
    def recalculate(self):
        default = self.weights == self.default_weights
        for feature in self.features:
            if default and feature["stored"] is not None:
                feature["iop"] = feature["stored"]
            elif not feature["has_norm"]:
                feature["iop"] = None
            else:
                # Liczba klas różni się między komórkami H3.
                total = sum(v * w for v, w in zip(feature["norm"], self.weights.values()))
                count = feature["classes"]
                feature["iop"] = round(total / count, 2) if count else 0.0

    # Metoda odświeża stan interfejsu po wywołaniu procedury przetwarzania danych.
    def update_scores(self):
        self.recalculate()
        self.clear_results()
        self.selected_id = None
        self.details.set("Kliknij heksagon, aby odczytać przeliczony IOP.")
        self.draw_map()
        self.status.set("Zastosowano wagi w bieżącym widoku.")

    # Metoda opróżnia listę wyników oraz widżet Listbox.
    def clear_results(self):
        self.matches.clear()
        self.results.delete(0, "end")

    # Metoda obsługuje formularz wyszukiwania.
    def search(self):
        # Usuń wcześniejsze wyniki i pobierz wartości kontrolek.
        self.clear_results()
        field = self.field_box.get()
        query = self.query.get().strip()
        # Przy pustym tekście wyświetl komunikat i zakończ metodę.
        if not query:
            self.status.set("Podaj fragment ID albo warunek liczbowy, np. >=0,1.")
            return
        if field != "ID":
            condition = re.fullmatch(r"(<=|>=|=|<|>)?\s*(-?\d+(?:[.,]\d+)?)", query)
            if not condition:
                messagebox.showerror("Wyszukiwanie", "Wpisz liczbę lub warunek, np. >=0,1.")
                return
            import operator
            compare = {"<": operator.lt, "<=": operator.le, ">": operator.gt,
                       ">=": operator.ge, "=": operator.eq}[condition[1] or "="]
            target = float(condition[2].replace(",", "."))
        for feature in self.features:
            if field == "ID":
                value = feature["id"]
                found = query.lower() in value.lower()
            else:
                value = feature["iop"] if field == "IOP" else feature["classes"]
                found = value is not None and compare(value, target)
            if found:
                self.matches.append(feature)
                self.results.insert("end", f"{feature['id']}  ·  {value}")
        self.status.set(f"Wyniki wyszukiwania: {len(self.matches)}")

    # Metoda obsługuje zdarzenie wyboru elementu Listbox.
    def focus_result(self, event=None):
        # curselection() zwraca indeksy aktualnie zaznaczonych elementów.
        selected = self.results.curselection()
        if selected:
            feature = self.matches[selected[0]]
            self.selected_id = feature["id"]
            self.visible["H3"] = True
            self.refresh_layers("H3")
            self.details.set(f"H3 ID: {feature['id']}\nIOP: {feature['iop']}\nLiczba klas: {feature['classes']}")
            self.fit_bounds(feature["bbox"])

    # Metoda zmienia flagi trybu interfejsu i tekst komunikatu.
    def start_point(self):
        self.measuring = False
        self.adding_point = True
        self.status.set("Kliknij położenie nowego punktu.")

    # Metoda obsługuje okno dialogowe i dane punktowe; sx, sy to pozycja w widżecie.
    def place_point(self, sx, sy):
        self.adding_point = False
        # askstring() zwraca wpisany tekst lub None po anulowaniu.
        name = simpledialog.askstring("Nowy punkt", "Nazwa:", initialvalue=f"Punkt {len(self.points)+1}")
        if name is None:
            return
        x, y = self.world_point(sx, sy)
        self.points.append((name.strip() or f"Punkt {len(self.points)+1}", x, y))
        self.visible["Punkty"] = True
        self.refresh_layers("Punkty")
        self.draw_map()
        self.status.set("Dodano punkt. Użyj „Zapisz punkty SHP”, aby zachować go na dysku.")

    # Metoda obsługuje zapis pliku za pomocą okna dialogowego.
    def save_points(self):
        # Zakończ metodę, gdy lista jest pusta.
        if not self.points:
            self.status.set("Dodaj przynajmniej jeden punkt.")
            return
        # Okno dialogowe pozwala wybrać ścieżkę zapisywanego pliku.
        name = filedialog.asksaveasfilename(defaultextension=".shp", filetypes=[("Shapefile", "*.shp")])
        if not name:
            return
        path = Path(name)
        try:
            import shapefile
            with shapefile.Writer(str(path), shapeType=shapefile.POINT, encoding="utf-8") as writer:
                writer.field("nazwa", "C", size=254)
                for label, x, y in self.points:
                    lon, lat = self.to_lonlat.transform(x, y)
                    writer.point(lon, lat)
                    writer.record(label)
            path.with_suffix(".prj").write_text(CRS.from_epsg(4326).to_wkt("WKT1_ESRI"), encoding="utf-8")
            path.with_suffix(".cpg").write_text("UTF-8", encoding="ascii")
        except Exception as error:
            messagebox.showerror("Zapis SHP", str(error))
            return
        self.status.set(f"Zapisano {len(self.points)} punktów: {path.name}")

    # Metoda przełącza jasny i ciemny motyw interfejsu.
    def toggle_theme(self):
        # Operator not odwraca wartość logiczną.
        self.dark = not self.dark
        # Rozpakuj jedną z dwóch krotek kolorów zależnie od wartości flagi.
        bg, fg, field = ("#222831", "#f0f3f6", "#374151") if self.dark else ("#f1f3f5", "#202428", "#ffffff")
        # Style pozwala konfigurować wygląd widżetów ttk.
        style = ttk.Style(self.root)
        style.theme_use("clam")
        # configure() ustawia opcje stylu, map() określa wygląd zależny od stanu widżetu.
        style.configure(".", background=bg, foreground=fg, fieldbackground=field)
        style.map("TCombobox", fieldbackground=[("readonly", field)], foreground=[("readonly", fg)])
        style.map("TNotebook.Tab", background=[("selected", field)], foreground=[("selected", fg)])
        # Widżety klasy tk konfigurowane są bezpośrednio.
        self.canvas.configure(background=bg)
        self.legend.configure(background=bg)
        for box in (self.results, self.layers_box):
            box.configure(background=field, foreground=fg)
        self.refresh_layers("H3")

    # Metoda obsługuje eksport pliku PDF z użyciem Pillow.
    def export_pdf(self):
        """Odtwarza widoczne elementy Canvas w kolejności ich narysowania."""
        # Pobierz nazwę pliku z okna zapisu i obsłuż anulowanie.
        name = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")])
        if not name:
            return
        try:
            width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
            page = Image.new("RGB", (width, height+32), self.canvas.cget("background"))
            draw = ImageDraw.Draw(page)
            photos = {str(photo): photo for photo in self.tile_photos}
            for item in self.canvas.find_all():
                kind = self.canvas.type(item)
                coords = self.canvas.coords(item)
                if kind == "image":
                    photo = photos[self.canvas.itemcget(item, "image")]
                    page.paste(ImageTk.getimage(photo).convert("RGB"), tuple(round(v) for v in coords))
                elif kind in ("polygon", "oval"):
                    fill = self.canvas.itemcget(item, "fill") or None
                    outline = self.canvas.itemcget(item, "outline") or None
                    if kind == "polygon":
                        draw.polygon(coords, fill=fill, outline=outline)
                    else:
                        draw.ellipse(coords, fill=fill, outline=outline)
                elif kind == "line":
                    draw.line(coords, fill=self.canvas.itemcget(item,"fill"),
                              width=max(1, round(float(self.canvas.itemcget(item,"width")))))
                elif kind == "text":
                    draw.text((coords[0], coords[1]-12), self.canvas.itemcget(item,"text"), fill="#111111")
            draw.rectangle((0,height,width,height+32), fill="white")
            draw.text((8,height+8), f"PSIP | H3 / IOP | {self.scale_text.get()}", fill="black")
            page.save(name, "PDF", resolution=self.root.winfo_fpixels("1i"))
        except Exception as error:
            messagebox.showerror("Eksport PDF", str(error))
            return
        self.status.set(f"Zapisano {Path(name).name}")


    # Metoda tworzy zakładkę zarządzania warstwami i legendę.
    def create_layers(self, parent):
        # Listbox przechowuje tekstowe pozycje panelu.
        self.layers_box = tk.Listbox(parent, height=8, exportselection=False)
        self.layers_box.pack(fill="x")
        # Kontener na przyciski ułożone w jednym wierszu.
        row = ttk.Frame(parent)
        row.pack(fill="x")
        # Lista par zawierających podpisy i funkcje obsługi przycisków.
        for label, action in [("Pokaż/ukryj", self.toggle_layer),
                              ("↑", lambda: self.move_layer(-1)),
                              ("↓", lambda: self.move_layer(1))]:
            ttk.Button(row, text=label, width=9, command=action).pack(side="left")
        # Dodaj pozostałe przyciski i nagłówek legendy.
        ttk.Button(parent, text="Wczytaj SHP", command=self.choose_shp).pack(fill="x", pady=6)
        ttk.Button(parent, text="Styl IOP", command=self.edit_style).pack(fill="x")
        ttk.Label(parent, text="Legenda", font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=6)
        # Canvas jest osobnym obszarem graficznym legendy.
        self.legend = tk.Canvas(parent, height=46, highlightthickness=0)
        self.legend.pack(fill="x")
        # Zmienna tekstowa powiązana z etykietą opisów.
        self.symbols = tk.StringVar()
        ttk.Label(parent, textvariable=self.symbols, wraplength=235).pack(anchor="w")
        self.refresh_layers("H3")

    # Metoda odświeża zawartość panelu warstw; selected wskazuje nazwę pozycji.
    def refresh_layers(self, selected):
        # Usuń dotychczasowe wpisy i utwórz pustą listę opisów.
        self.layers_box.delete(0, "end")
        symbols = []
        # Pętla odczytuje pozycje w kolejności zapisanej w self.order.
        for key in self.order:
            # Wyrażenie warunkowe wybiera jeden z dwóch znaków.
            mark = "✓" if self.visible[key] else "–"
            self.layers_box.insert("end", f"{mark}  {key}")
            # continue przechodzi do następnej iteracji pętli.
            if not self.visible[key]:
                continue
            if key == "Punkty":
                symbols.append("Punkty — niebieskie znaczniki")
            elif key == "OSM":
                symbols.append("OSM — podkład rastrowy")
            elif key == "H3":
                symbols.append("H3 — kolor komórki oznacza IOP; szary = brak danych")
            else:
                symbols.append(f'{key} — {self.imported[key]["symbol"]}')
        # index() zwraca pozycję elementu na liście; join() łączy teksty separatorem.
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

    # Metoda obsługuje przycisk zmiany widoczności warstwy.
    def toggle_layer(self):
        selection = self.layers_box.curselection()
        if selection:
            key = self.order[selection[0]]
            self.visible[key] = not self.visible[key]
            self.refresh_layers(key)
            self.draw_map()

    # Metoda obsługuje zmianę kolejności elementów; direction określa przesunięcie indeksu.
    def move_layer(self, direction):
        # Odczytaj zaznaczenie i zakończ metodę, jeśli go nie ma.
        selection = self.layers_box.curselection()
        if not selection:
            return
        # Oblicz nowy indeks z wykorzystaniem dotychczasowej pozycji.
        old = selection[0]
        new = old + direction
        # Sprawdź, czy indeks mieści się w granicach listy.
        if 0 <= new < len(self.order):
            # pop() usuwa i zwraca element, insert() wstawia go pod nowym indeksem.
            key = self.order.pop(old)
            self.order.insert(new, key)
            self.refresh_layers(key)
            self.draw_map()

    # Metoda obsługuje okna dialogowe zmiany ustawień stylu.
    def edit_style(self):
        # Rozpakuj krotkę self.style do czterech zmiennych lokalnych.
        low, high, negative, positive = self.style
        # askstring() umożliwia podanie tekstu z wartością początkową.
        low = simpledialog.askstring("Styl IOP", "Dolna granica:", initialvalue=str(low))
        if low is None:
            return
        high = simpledialog.askstring("Styl IOP", "Górna granica:", initialvalue=str(high))
        if high is None:
            return
        # Próba konwersji tekstu na liczby i obsługa wyjątku.
        try:
            low = float(low.replace(",", "."))
            high = float(high.replace(",", "."))
        except ValueError:
            messagebox.showerror("Styl IOP", "Wpisz granice jako liczby, np. -0,5 i 0,5.")
            return
        if not (math.isfinite(low) and math.isfinite(high) and low < 0 < high):
            messagebox.showerror("Styl IOP", "Zakres musi obejmować zero między dwiema skończonymi granicami.")
            return
        # askcolor() otwiera okno wyboru koloru; indeks 1 pobiera tekstowy kod HEX.
        negative = colorchooser.askcolor(negative, title="Kolor dla dolnej granicy")[1]
        if not negative:
            return
        positive = colorchooser.askcolor(positive, title="Kolor dla górnej granicy")[1]
        if positive:
            self.style = (low, high, negative, positive)
            self.refresh_layers("H3")
            self.draw_map()

    # Metoda obsługuje wybór pliku SHP i odczyt informacji o jego układzie.
    def choose_shp(self):
        # Okno otwierania pliku ogranicza widoczne rozszerzenia filtrem.
        name = filedialog.askopenfilename(filetypes=[("Shapefile", "*.shp")])
        if not name:
            return
        # Path reprezentuje wybraną ścieżkę.
        path = Path(name)
        try:
            # with_suffix() zastępuje rozszerzenie ścieżki.
            prj = path.with_suffix(".prj")
            # exists() sprawdza istnienie pliku.
            if prj.exists():
                crs = CRS.from_wkt(prj.read_text(encoding="utf-8-sig"))
            else:
                crs = simpledialog.askstring("Układ warstwy", "Brak .prj. Podaj znany kod EPSG:")
                if not crs:
                    return
            self.load_shp(path, crs)
        except Exception as error:
            messagebox.showerror("Import SHP", str(error))

    # Metoda obsługuje odczyt danych SHP; path to ścieżka, crs to układ współrzędnych.
    def load_shp(self, path, crs):
        # Import biblioteki wewnątrz metody pozwala obsłużyć jej brak osobnym wyjątkiem.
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

    # Metoda rysuje dane importowane; key jest kluczem słownika warstw.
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


    # Metoda tworzy panel szczegółów wewnątrz przekazanego kontenera parent.
    def create_details(self, parent):

        # Utwórz ramkę z podpisem oraz ustaw margines wewnętrzny.
        frame = ttk.LabelFrame(
            parent,
            text="Wybrany heksagon",
            padding=10,
        )
        frame.pack(fill="x")

        # Zmienna tekstowa z początkowym komunikatem dla użytkownika.
        self.details = tk.StringVar(
            value="Kliknij heksagon na mapie."
        )

        # Etykieta powiązana z StringVar; wraplength określa szerokość zawijania tekstu.
        ttk.Label(
            frame,
            textvariable=self.details,
            justify="left",
            wraplength=240,
        ).pack(anchor="w")

    # ========================================================
    # POBRANIE DANYCH Z POSTGIS
    # ========================================================

    # Metoda obsługuje pobieranie danych z bazy PostgreSQL/PostGIS.
    def load_data(self):

        # Import sterownika bazy danych i obsługa jego ewentualnego braku.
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

        # Zainicjalizuj referencję do połączenia wartością None.
        connection = None

        try:
            # connect() tworzy połączenie z parametrami pobranymi z formularza.
            connection = psycopg2.connect(
                host=self.host.get().strip(),
                port=int(self.port.get()),
                dbname=self.database.get().strip(),
                user=self.username.get().strip(),
                password=self.password.get(),
                connect_timeout=10,
            )

            # Baza danych tylko do odczytu.
            # set_session() ustawia tryb sesji bazy danych.
            connection.set_session(
                readonly=True,
                autocommit=True,
            )

            # Kursor w bloku with jest automatycznie zamykany po opuszczeniu bloku.
            with connection.cursor() as cursor:

                # Kolejność kolumn odpowiada kolejności klas w iop_weights.py.
                columns = ", ".join(f'n."n_{name}"' for name in self.default_weights)
                cursor.execute(f"""
                    SELECT
                        h.h3_id,
                        h.wsp_iop_norm,
                        h.liczba_klas_iop,
                        ST_AsGeoJSON(
                            ST_Transform(h.geom, 3857),
                            3
                        ), {columns}
                    FROM {table} AS h
                    LEFT JOIN grid.iop_h3_r{resolution} AS n ON n.h3_id = h.h3_id
                    ORDER BY h.h3_id
                """)

                # fetchall() pobiera wszystkie wiersze wyniku wykonanego zapytania.
                rows = cursor.fetchall()

        # Przechwyć wyjątek i pokaż komunikat o błędzie.
        except Exception as error:

            messagebox.showerror(
                "Blad PostGIS",
                str(error),
            )

            self.status.set(
                "Nie udalo sie wczytac danych."
            )
            return

        # finally wykonuje się także po wystąpieniu wyjątku lub return.
        finally:
            # Zamknij połączenie tylko wtedy, gdy referencja nie jest None.
            if connection is not None:
                connection.close()

        # Utwórz pustą listę na dane.
        features = []

        # Rozpakowanie sekwencji: gwiazdka zbiera pozostałe elementy do listy.
        for h3_id, iop, classes, geom_json, *normalized in rows:

            if geom_json is None:
                continue

            # json.loads() przekształca tekst JSON na obiekt Pythona.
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
                "classes": classes or 0,
                "stored": float(iop) if iop is not None else None,
                "norm": [float(v or 0) for v in normalized],
                "has_norm": any(v is not None for v in normalized),
                "polygons": polygons,
                "bbox": (
                    min(xs), min(ys),
                    max(xs), max(ys),
                ),
            })

        self.measuring = False
        self.measure_points.clear()
        self.features = features
        self.recalculate()
        self.clear_results()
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

    # Metoda wywołująca procedurę dopasowania widoku.
    def fit_map(self):

        boxes = [feature["bbox"] for feature in self.features]
        boxes.extend((x, y, x, y) for name, x, y in self.points)
        boxes.extend(layer["bounds"] for layer in self.imported.values())
        if not boxes:
            self.draw_map()
            return
        bounds = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                  max(b[2] for b in boxes), max(b[3] for b in boxes))
        self.fit_bounds(bounds)

    # Metoda obsługująca przycisk przybliżenia do zaznaczenia.
    def zoom_selected(self):
        for feature in self.features:
            if feature["id"] == self.selected_id:
                self.fit_bounds(feature["bbox"])
                return
        self.status.set("Najpierw kliknij heksagon.")

    # Metoda pomocnicza przyjmuje krotkę granic bounds.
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

    # Metoda przyjmuje dwie współrzędne i zwraca krotkę dwóch wartości.
    def world_to_screen(self, x, y):

        screen_x = x * self.scale + self.offset_x
        screen_y = -y * self.scale + self.offset_y

        return screen_x, screen_y

    # ========================================================
    # RYSOWANIE MAPY
    # ========================================================

    # Metoda odświeża elementy graficzne widżetu Canvas.
    def draw_map(self):

        # delete("all") usuwa dotychczasowe elementy graficzne.
        self.canvas.delete("all")
        self.item_lookup = {}

        # clear() usuwa wszystkie elementy listy.
        self.tile_photos.clear()
        for key in reversed(self.order):
            if self.visible[key]:
                if key == "Punkty":
                    for name, x, y in self.points:
                        sx, sy = self.world_to_screen(x, y)
                        self.canvas.create_oval(sx-4, sy-4, sx+4, sy+4, fill="#2586ef", outline="#112244")
                elif key == "OSM":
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

    # Metoda tworzy elementy graficzne odpowiadające danym.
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

    # Metoda odpowiada za graficzne elementy pomiaru.
    def draw_measurement(self):
        screen_points = []
        for x, y in self.measure_points:
            sx, sy = self.world_to_screen(x, y)
            screen_points.extend((sx, sy))
            self.canvas.create_oval(sx-4, sy-4, sx+4, sy+4, fill="navy", outline="#112244")
        if len(screen_points) == 4:
            self.canvas.create_line(*screen_points, fill="navy", width=2)

    # ========================================================
    # WYBIERANIE HEKSAGONU
    # ========================================================

    # Metoda obsługuje zdarzenie wyboru obiektu; x i y to współrzędne kursora.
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

    # Metoda pomocnicza przyjmuje dwie współrzędne ekranowe i zwraca krotkę.
    def world_point(self, sx, sy):
        # Odwracamy przesunięcie i skalowanie zastosowane w world_to_screen.
        return (sx - self.offset_x) / self.scale, (self.offset_y - sy) / self.scale

    # Metoda obsługuje zdarzenie ruchu kursora; event zawiera jego pozycję.
    def show_coordinates(self, event):
        x, y = self.world_point(event.x, event.y)
        lon, lat = self.to_lonlat.transform(x, y)
        self.coordinates.set(f"EPSG:4326   lon {lon:.5f}°   lat {lat:.5f}°")

    # Metoda zmienia stan trybu pomiarowego interfejsu.
    def start_measure(self):
        self.adding_point = False
        self.measuring = True
        self.measure_points.clear()
        self.status.set("Kliknij początek odcinka.")
        self.draw_map()

    # Metoda obsługuje kliknięcie w trybie pomiarowym.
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

    # Metoda czyści wybrane dane sesji interfejsu.
    def logout(self):
        # Połączenie SQL zamykamy po odczycie. Tutaj czyścimy dane sesji okna.
        self.adding_point = False
        self.clear_results()
        self.features.clear()
        self.selected_id = None
        self.password.set("")
        self.measuring = False
        self.measure_points.clear()
        self.coordinates.set("EPSG:4326 —")
        self.details.set("Kliknij heksagon na mapie.")
        self.status.set("Wylogowano.")
        self.draw_map()

    # Metoda zwraca obiekt Path na podstawie klucza złożonego z trzech elementów.
    def tile_file(self, key):
        # Rozpakuj trzy elementy krotki key do zmiennych z, x, y.
        z, x, y = key
        # Operator / obiektu Path dołącza kolejne części ścieżki.
        return CACHE_DIR / str(z) / str(x) / f"{y}.png"

    # Metoda przekazuje zadanie do puli wątków.
    def request_tile(self, key):
        # Tylko główny wątek aktualizuje listę oczekujących kafelków.
        # Sprawdź przynależność klucza do zbioru przed dodaniem.
        if key not in self.tile_pending:
            self.tile_pending.add(key)
            # submit() przekazuje funkcję wraz z argumentem do wykonania w puli.
            self.pool.submit(self.download_tile, key)

    # Metoda obsługuje pobieranie i zapisywanie pliku obrazu.
    def download_tile(self, key):
        # Ustal ścieżkę docelową oraz początkową wartość ścieżki tymczasowej.
        path = self.tile_file(key)
        temp = None
        try:
            import tempfile
            z, x, y = key
            # format() podstawia argumenty do szablonu adresu; headers ustawia nagłówki HTTP.
            request = urllib.request.Request(OSM_URL.format(z=z, x=x, y=y),
                                             headers={"User-Agent": "PSIP-H3-Geoportal/2.0"})
            # Otwórz połączenie HTTP z limitem czasu; with zapewnia zamknięcie zasobu.
            with urllib.request.urlopen(request, timeout=6) as response:
                data = response.read()
            # Utwórz katalog nadrzędny wraz z brakującymi katalogami pośrednimi.
            path.parent.mkdir(parents=True, exist_ok=True)
            # Zapisz pobrane bajty w pliku tymczasowym.
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                temp = Path(file.name)
                file.write(data)
            # Pillow sprawdza, czy plik jest prawidłowym obrazem.
            with Image.open(temp) as image:
                image.verify()
            # replace() przenosi plik tymczasowy pod docelową ścieżkę.
            temp.replace(path)
            success = True
        # Obsłuż błędy wejścia/wyjścia oraz nieprawidłowe wartości.
        except (OSError, ValueError):
            success = False
        # Usuń plik tymczasowy, jeżeli istnieje.
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        # Przekaż krotkę z kluczem i wynikiem zadania do kolejki.
        self.tile_queue.put((key, success))

    # Metoda odczytuje wyniki z kolejki w głównym wątku GUI.
    def check_tiles(self):
        changed = False
        # Odczytuj elementy kolejki bez blokowania wątku.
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

    # Metoda obsługuje zamykanie aplikacji.
    def close(self):
        # Zamknij pulę wątków bez oczekiwania na zadania i anuluj zadania oczekujące.
        self.pool.shutdown(wait=False, cancel_futures=True)
        # destroy() niszczy główne okno Tkinter.
        self.root.destroy()


    # Metoda obsługuje rysowanie rastrowego podkładu.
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

    # Metoda planuje odrysowanie za pomocą mechanizmu zdarzeń Tkinter.
    def schedule_draw(self):

        # Zaplanuj zadanie tylko wtedy, gdy żadne nie jest zapisane w atrybucie.
        if self.draw_job is None:
            self.draw_job = self.root.after(
                100,
                self.deferred_draw
            )

    # Metoda wywoływana przez zaplanowane zadanie.
    def deferred_draw(self):

        # Wyczyść identyfikator zadania przed wywołaniem metody rysującej.
        self.draw_job = None
        self.draw_map()

    # Metoda obsługuje naciśnięcie przycisku myszy.
    def on_press(self, event):

        # Zapisz pozycję zdarzenia jako krotkę i wyzeruj flagę.
        self.drag_start = (event.x, event.y)
        self.last_mouse = (event.x, event.y)
        self.dragged = False

    # Metoda obsługuje ruch myszy podczas przeciągania.
    def on_drag(self, event):

        # Zakończ metodę, jeśli nie zapisano poprzedniej pozycji.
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

    # Metoda obsługuje zwolnienie przycisku myszy.
    def on_release(self, event):

        if self.dragged:
            self.draw_map()
        elif self.adding_point:
            self.place_point(event.x, event.y)
        elif self.measuring:
            self.measure_click(event.x, event.y)
        else:
            self.select_hexagon(event.x, event.y)

        # Przywróć początkowe wartości atrybutów zdarzenia.
        self.drag_start = None
        self.last_mouse = None
        self.dragged = False

    # ========================================================
    # PRZYBLIZANIE I ODDALANIE
    # ========================================================

    # Metoda obsługuje zdarzenie kółka myszy.
    def on_zoom(self, event):

        # getattr() pobiera atrybut obiektu lub zwraca wartość domyślną.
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

# Funkcja główna uruchamia aplikację Tkinter.
def main():

    # Tk() tworzy główne okno aplikacji.
    root = tk.Tk()
    # Utwórz obiekt klasy, przekazując okno jako argument konstruktora.
    IOPApplication(root)
    # mainloop() uruchamia pętlę obsługi zdarzeń okna.
    root.mainloop()


# Warunek jest prawdziwy przy bezpośrednim uruchomieniu pliku, a nie podczas importu.
if __name__ == "__main__":
    main()

