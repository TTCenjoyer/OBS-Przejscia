"""Integracja OBS z serwerem turnieju TTC: scena na programie zależy od tego, co pokazuje ekran widowni.

Skrypt słucha publicznego strumienia stanu ekranu (`/events?role=screen`), niczego do serwera nie wysyła.
Gdy turniej przechodzi w przerwę techniczną, OBS przełącza się na scenę przerwy; po przerwie wraca na
scenę z ekranem turnieju. Przełączenie przechodzi przez zwykłe reguły przejść z panelu „Przejścia scen”
(Zanikanie, wyciszanie mikrofonu, muzyka przerwy).

Tryb „tylko przerwa” (komputer realizacji): skrypt rusza tylko scenę przerwy. Po wejściu w przerwę zapamiętuje,
jaką scenę miał operator, przełącza na scenę przerwy, a po przerwie wraca dokładnie do zapamiętanej sceny.
Kamer, sceny otwarcia ani ekranu turnieju wtedy nie dotyka.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

try:
    import obspython as obs
except ImportError:  # testy poza OBS
    obs = None

DEFAULT_SERVER = 'http://localhost:3000'
USER_AGENT = 'TTC-OBS/1.0'  # domyślny „Python-urllib” jest odrzucany przez Cloudflare (403), więc sceny by się nie przełączały
MAIN_SCENE = 'Turniej — Ekran'
MAIN_SOURCE = 'Turniej | Ekran'
BREAK_SCENE = 'Przerwa — Beyond the Sea'
INTRO_SCENE = '02 | Times Square LIVE'
BLACK_SCENE = 'Czerń'
TS_MEDIA = 'Times Square - tlo 30 s + tracking'  # źródło filmu w scenie Times Square (z repozytorium Times-Square-OBS)
CREDITS_SCENE = 'Napisy końcowe — sala'
CREDITS_SOURCE = 'Turniej | Napisy na salę'
CREDITS_FILE = 'C:\\TTC\\Napisy-koncowe\\Napisy-koncowe-FINAL-z-obsada-i-sponsorami.mp4'  # film na tablicę i głośniki sali
PORTRAIT_SCENE = 'Ochrymiuk'  # pionowa scena na telewizor: film Times Square pokazuje się tam na czas odtwarzania
TS_FALLBACK_S = 30.0  # czas jednego przejścia filmu, gdy OBS nie poda długości
POLL_MS = 250

server = DEFAULT_SERVER
auto_switch = True
main_scene = MAIN_SCENE
break_scene = BREAK_SCENE
intro_scene = INTRO_SCENE
black_scene = BLACK_SCENE
credits_file = CREDITS_FILE
listener = None
last_state = None  # ostatni stan z serwera (czasomierz Times Square liczy się też bez nowych zdarzeń)
times_mem = {'started': None, 'done': False, 'cue_at': 0}
break_only = False  # tryb „tylko przerwa” (patrz opis na górze)
saved_scene = None  # scena sprzed przerwy, do której wracamy w trybie „tylko przerwa”
last_scene = ''  # ostatnia scena operatora poza sceną przerwy (też gdy operator sam wszedł wcześniej na scenę przerwy)
applied = None  # ostatnio wykonane przełączenie: 'main' albo 'break'
warned = set()


# ---- logika niezależna od OBS (testowana osobno) ----

def normalize_server(value):
    """Adres serwera bez końcowego ukośnika; pusty tekst, gdy adres jest nieprawidłowy."""
    value = (value or '').strip().rstrip('/')
    if not value:
        return ''
    if '://' not in value:
        value = 'http://' + value
    if not value.startswith(('http://', 'https://')):
        return ''
    return value


def screen_url(base):
    # obs=1: strona nie odtwarza muzyki przerwy (gra ją OBS) i nie pokazuje podpowiedzi o dźwięku
    return normalize_server(base) + '/screen?obs=1'


def iter_events(lines):
    """Zdarzenia SSE: z kolejnych linii (bytes lub str) zwraca zdekodowane obiekty JSON."""
    buffer = []
    for raw in lines:
        line = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
        line = line.rstrip('\r\n')
        if line.startswith('data:'):
            buffer.append(line[5:].lstrip())
        elif line == '' and buffer:
            text, buffer = '\n'.join(buffer), []
            try:
                yield json.loads(text)
            except ValueError:
                continue


def wanted_scene(state):
    """'break' w przerwie technicznej; przed startem turnieju (jeszcze bez rundy) 'black' (czerń) albo 'intro' (Times Square) na sygnał
    z panelu (`boardCue`); 'credits' po wciśnięciu „Napisy końcowe” w finale; inaczej 'main'. Serwer bez pola `boardCue` (starsza wersja) zachowuje dawne zachowanie: 'intro'.

    None, gdy stan jest nieczytelny."""
    if not isinstance(state, dict):
        return None
    if state.get('view') == 'break':
        return 'break'
    if not state.get('round'):
        cue = state.get('boardCue')
        return 'intro' if cue in (None, 'times') else 'black'
    if state.get('round') == 4 and state.get('view') == 'round' and (state.get('r4') or {}).get('credits'):
        return 'credits'
    return 'main'


def times_step(state, mem, now, duration):
    """Times Square leci jeden raz do końca, potem tablica wraca do czerni (aż do startu gry).

    state: stan z serwera przed startem z `boardCue` = 'times'; mem: pamięć {'started','done','cue_at'}; now: zegar (s);
    duration: długość jednego przejścia filmu (s). Zwraca 'intro' (Times Square) albo 'black' (czerń).
    Ponowne wciśnięcie „Times Square” w panelu (nowe `boardCueAt`) puszcza film od nowa."""
    cue = state.get('boardCue')
    cue_at = state.get('boardCueAt') or 0
    if cue != 'times':
        mem.update(started=None, done=False, cue_at=cue_at)
        return 'black' if cue == 'black' else 'intro'  # brak pola `boardCue` (starszy serwer): dawne zachowanie, bez czasomierza
    if cue_at != mem.get('cue_at'):
        mem.update(started=None, done=False, cue_at=cue_at)
    if mem.get('done'):
        return 'black'
    if mem.get('started') is None:
        mem['started'] = now
    if now - mem['started'] >= max(1.0, duration - 0.5):  # lekko przed końcem, żeby nie mignęło zapętlenie
        mem['done'] = True
        return 'black'
    return 'intro'


def break_action(state, in_break):
    """Tryb „tylko przerwa”: 'enter' przy wejściu w przerwę, 'leave' przy wyjściu z niej, inaczej None."""
    if not isinstance(state, dict):
        return None
    now = state.get('view') == 'break'
    if now and not in_break:
        return 'enter'
    if not now and in_break:
        return 'leave'
    return None


class Listener(threading.Thread):
    """Czyta strumień stanu w osobnym wątku i trzyma ostatni stan; ponawia połączenie po błędzie."""

    def __init__(self, base):
        super().__init__(daemon=True)
        self.base = base
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.latest = None
        self.connected = False
        self.error = ''

    def take(self):
        with self.lock:
            state, self.latest = self.latest, None
        return state

    def run(self):
        delay = 1
        while not self.stop_event.is_set():
            try:
                request = urllib.request.Request(self.base + '/events?role=screen', headers={'Accept': 'text/event-stream', 'User-Agent': USER_AGENT})
                with urllib.request.urlopen(request, timeout=30) as response:
                    self.connected, self.error, delay = True, '', 1
                    for event in iter_events(response):
                        with self.lock:
                            self.latest = event
                        if self.stop_event.is_set():
                            break
            except (urllib.error.URLError, OSError, ValueError) as error:
                self.error = str(error)
            self.connected = False
            self.stop_event.wait(delay)
            delay = min(delay * 2, 10)

    def stop(self):
        self.stop_event.set()


# ---- część OBS ----

def log(level, text):
    if obs is not None:
        obs.script_log(level, text)


def warn_once(key, text):
    if key not in warned:
        warned.add(key)
        log(obs.LOG_WARNING, text)


def ensure_main_scene():
    """Tworzy scenę z ekranem turnieju (źródło przeglądarkowe na całą planszę) albo aktualizuje jego adres."""
    base = normalize_server(server)
    if not base:
        return False
    existing = obs.obs_get_source_by_name(main_scene)
    scene = obs.obs_scene_from_source(existing) if existing else obs.obs_scene_create(main_scene)
    if not scene:
        if existing:
            obs.obs_source_release(existing)
        return False
    settings = obs.obs_data_create()
    video = obs.obs_video_info()
    width, height = (1920, 1080)
    if obs.obs_get_video_info(video):
        width, height = video.base_width, video.base_height
    obs.obs_data_set_string(settings, 'url', screen_url(base))
    obs.obs_data_set_int(settings, 'width', width)
    obs.obs_data_set_int(settings, 'height', height)
    obs.obs_data_set_bool(settings, 'reroute_audio', True)  # dźwięki rund trafiają do miksera OBS
    obs.obs_data_set_bool(settings, 'shutdown', False)
    source = obs.obs_get_source_by_name(MAIN_SOURCE)
    if source:
        obs.obs_source_update(source, settings)
    else:
        source = obs.obs_source_create('browser_source', MAIN_SOURCE, settings, None)
        if source and not obs.obs_scene_find_source(scene, MAIN_SOURCE):
            obs.obs_scene_add(scene, source)
    if source:
        obs.obs_source_release(source)
    obs.obs_data_release(settings)
    if existing:
        obs.obs_source_release(existing)
    else:
        obs.obs_scene_release(scene)
    return True


def switch_to(name):
    source = obs.obs_get_source_by_name(name)
    if not source:
        warn_once('missing:' + name, 'Nie ma sceny „' + name + '”. Utwórz ją albo ustaw jej nazwę we właściwościach skryptu.')
        return False
    try:
        if obs.obs_frontend_preview_program_mode_active():
            # w trybie studia: scena trafia na podgląd i od razu przechodzi na program zwykłym przejściem
            obs.obs_frontend_set_current_preview_scene(source)
            obs.obs_frontend_preview_program_trigger_transition()
        else:
            obs.obs_frontend_set_current_scene(source)
    finally:
        obs.obs_source_release(source)
    return True


def current_scene_name():
    source = obs.obs_frontend_get_current_scene()
    if not source:
        return ''
    try:
        return obs.obs_source_get_name(source) or ''
    finally:
        obs.obs_source_release(source)


def times_duration():
    """Długość jednego przejścia filmu Times Square (s) z OBS albo wartość domyślna."""
    source = obs.obs_get_source_by_name(TS_MEDIA)
    if not source:
        return TS_FALLBACK_S
    try:
        ms = obs.obs_source_media_get_duration(source)
    finally:
        obs.obs_source_release(source)
    return ms / 1000.0 if ms and ms > 0 else TS_FALLBACK_S


def scene_exists(name):
    source = obs.obs_get_source_by_name(name)
    if source:
        obs.obs_source_release(source)
    return source is not None


def ensure_black_scene():
    """Tworzy scenę czerni (czarny prostokąt na całą planszę), jeśli jej nie ma."""
    if scene_exists(black_scene):
        return True
    scene = obs.obs_scene_create(black_scene)
    if not scene:
        return False
    video = obs.obs_video_info()
    width, height = (1920, 1080)
    if obs.obs_get_video_info(video):
        width, height = video.base_width, video.base_height
    settings = obs.obs_data_create()
    obs.obs_data_set_int(settings, 'color', 0xFF000000)  # ABGR: nieprzezroczysta czerń
    obs.obs_data_set_int(settings, 'width', width)
    obs.obs_data_set_int(settings, 'height', height)
    source = obs.obs_source_create('color_source_v3', 'Czerń | tło', settings, None)
    if source:
        obs.obs_scene_add(scene, source)
        obs.obs_source_release(source)
    obs.obs_data_release(settings)
    obs.obs_scene_release(scene)
    return True


def ensure_credits_scene():
    """Scena z filmem napisów końcowych na salę (tablica i głośniki). False, gdy brak pliku filmu."""
    if not os.path.isfile(credits_file):
        return False
    existing = obs.obs_get_source_by_name(CREDITS_SCENE)
    scene = obs.obs_scene_from_source(existing) if existing else obs.obs_scene_create(CREDITS_SCENE)
    if not scene:
        if existing:
            obs.obs_source_release(existing)
        return False
    settings = obs.obs_data_create()
    obs.obs_data_set_bool(settings, 'is_local_file', True)
    obs.obs_data_set_string(settings, 'local_file', credits_file)
    obs.obs_data_set_bool(settings, 'looping', False)
    obs.obs_data_set_bool(settings, 'restart_on_activate', True)   # od początku przy każdym wejściu na scenę
    obs.obs_data_set_bool(settings, 'close_when_inactive', True)
    obs.obs_data_set_bool(settings, 'clear_on_media_end', False)   # na końcu zostaje plansza „Dziękujemy”
    source = obs.obs_get_source_by_name(CREDITS_SOURCE)
    if source:
        obs.obs_source_update(source, settings)
    else:
        source = obs.obs_source_create('ffmpeg_source', CREDITS_SOURCE, settings, None)
        if source and not obs.obs_scene_find_source(scene, CREDITS_SOURCE):
            obs.obs_scene_add(scene, source)
    if source:
        # dźwięk filmu ma iść na urządzenie monitorowania, czyli głośniki sali
        obs.obs_source_set_monitoring_type(source, obs.OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT)
        obs.obs_source_release(source)
    obs.obs_data_release(settings)
    if existing:
        obs.obs_source_release(existing)
    else:
        obs.obs_scene_release(scene)
    return True


def scene_for(kind):
    if kind == 'credits':
        # scenę tworzy tylko zdarzenie po załadowaniu (wątek interfejsu); tworzenie z timera zawieszałoby obraz
        if scene_exists(CREDITS_SCENE):
            return CREDITS_SCENE
        warn_once('credits:' + credits_file, 'Nie ma pliku z napisami „' + credits_file + '”, pokazuję ekran turnieju.')
        return main_scene
    if kind == 'break':
        return break_scene
    if kind == 'black':
        if scene_exists(black_scene):
            return black_scene
        warn_once('black:' + black_scene, 'Nie ma sceny czerni „' + black_scene + '”, pokazuję ekran turnieju.')
        return main_scene
    if kind == 'intro':
        # otwarcie (np. Times Square) tylko jeśli taka scena istnieje; bez niej od razu ekran turnieju
        if scene_exists(intro_scene):
            return intro_scene
        warn_once('intro:' + intro_scene, 'Nie ma sceny otwarcia „' + intro_scene + '”, pokazuję ekran turnieju.')
    return main_scene


def show_on_portrait(visible):
    """Film Times Square na pionowym telewizorze: włącza/wyłącza go w scenie pionowej (jeśli tam jest)."""
    scene_source = obs.obs_get_source_by_name(PORTRAIT_SCENE)
    if not scene_source:
        return
    item = obs.obs_scene_find_source(obs.obs_scene_from_source(scene_source), TS_MEDIA)
    if item and obs.obs_sceneitem_visible(item) != visible:
        obs.obs_sceneitem_set_visible(item, visible)
    obs.obs_source_release(scene_source)


def tick_break_only(state):
    """Tryb „tylko przerwa”: przerwa → scena przerwy, po przerwie powrót do zapamiętanej sceny."""
    global applied, saved_scene, last_scene
    in_break = applied == 'break'
    if not in_break:
        now = current_scene_name()
        if now and now != break_scene:
            last_scene = now
    action = break_action(state, in_break)
    if action == 'enter':
        if switch_to(break_scene):
            saved_scene = last_scene or None
            applied = 'break'
            log(obs.LOG_INFO, 'Turniej: przerwa, scena „' + break_scene + '” (wrócę do „' + (saved_scene or '?') + '”).')
    elif action == 'leave':
        target = saved_scene
        if target and scene_exists(target):
            switch_to(target)
            log(obs.LOG_INFO, 'Turniej: koniec przerwy, wracam do sceny „' + target + '”.')
        else:
            warn_once('nosaved', 'Koniec przerwy, ale nie znam sceny, do której wrócić. Przełącz scenę ręcznie.')
        applied, saved_scene = None, None


def tick():
    global applied, last_state
    if listener is None:
        return
    fresh = listener.take()
    if fresh is not None:
        last_state = fresh
    state = last_state
    if state is None:
        return
    if break_only:
        # co takt, nie tylko po nowym stanie: po starcie OBS wczytanie kolekcji nadpisuje scenę i przerwę trzeba włączyć ponownie
        if auto_switch:
            tick_break_only(state)
        return
    wanted = wanted_scene(state)
    if wanted == 'intro' and isinstance(state, dict) and state.get('boardCue') == 'times':
        wanted = times_step(state, times_mem, time.monotonic(), times_duration())
    if auto_switch:
        show_on_portrait(wanted == 'intro' and isinstance(state, dict) and state.get('boardCue') == 'times')
    if wanted is None or not auto_switch or wanted == applied:
        return
    name = scene_for(wanted)
    if switch_to(name):
        applied = wanted
        log(obs.LOG_INFO, 'Turniej: scena „' + name + '”.')


def on_event(event):
    global applied
    if event in (obs.OBS_FRONTEND_EVENT_FINISHED_LOADING, obs.OBS_FRONTEND_EVENT_SCENE_COLLECTION_CHANGED):
        applied = None
        warned.clear()
        if break_only:
            return  # tryb „tylko przerwa” nie tworzy sceny ekranu turnieju
        try:
            ensure_black_scene()
            ensure_main_scene()
            ensure_credits_scene()
        except Exception as error:  # nie blokuj ładowania OBS błędem tworzenia sceny
            log(obs.LOG_WARNING, 'Nie udało się utworzyć sceny ekranu turnieju: ' + str(error))


def start_listener():
    global listener
    stop_listener()
    base = normalize_server(server)
    if base:
        listener = Listener(base)
        listener.start()


def stop_listener():
    global listener
    if listener is not None:
        listener.stop()
        listener = None


def script_description():
    status = 'Brak adresu serwera.'
    if listener is not None:
        status = 'Połączono z serwerem turnieju.' if listener.connected else 'Łączenie z serwerem turnieju… ' + listener.error
    return ('<b>Turniej TTC: sceny OBS według stanu gry</b><br>Przerwa techniczna w turnieju przełącza OBS na scenę przerwy, '
            'a po niej wraca na scenę z ekranem turnieju. Przed startem turnieju pokazuje scenę otwarcia (np. Times Square). Skrypt tylko czyta stan ekranu widowni.<br><br>' + status)


def script_defaults(settings):
    obs.obs_data_set_default_string(settings, 'server', DEFAULT_SERVER)
    obs.obs_data_set_default_bool(settings, 'auto_switch', True)
    obs.obs_data_set_default_bool(settings, 'break_only', False)
    obs.obs_data_set_default_string(settings, 'main_scene', MAIN_SCENE)
    obs.obs_data_set_default_string(settings, 'break_scene', BREAK_SCENE)
    obs.obs_data_set_default_string(settings, 'intro_scene', INTRO_SCENE)
    obs.obs_data_set_default_string(settings, 'black_scene', BLACK_SCENE)
    obs.obs_data_set_default_string(settings, 'credits_file', CREDITS_FILE)


def script_properties():
    props = obs.obs_properties_create()
    obs.obs_properties_add_text(props, 'server', 'Adres serwera turnieju', obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_bool(props, 'auto_switch', 'Przełączaj sceny automatycznie')
    obs.obs_properties_add_bool(props, 'break_only', 'Tylko przerwa (komputer realizacji: nie ruszaj kamer, po przerwie wróć do poprzedniej sceny)')
    obs.obs_properties_add_text(props, 'main_scene', 'Scena z ekranem turnieju', obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(props, 'break_scene', 'Scena przerwy', obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(props, 'intro_scene', 'Scena otwarcia (Times Square, na sygnał z panelu)', obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(props, 'black_scene', 'Scena czerni (przed startem turnieju)', obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(props, 'credits_file', 'Film z napisami końcowymi na salę (ścieżka)', obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_button(props, 'create', 'Utwórz / napraw scenę ekranu turnieju',
                                  lambda *_: (ensure_main_scene(), ensure_credits_scene(), True)[2])
    return props


def script_update(settings):
    global server, auto_switch, break_only, main_scene, break_scene, intro_scene, black_scene, credits_file, applied, saved_scene, last_scene
    new_server = obs.obs_data_get_string(settings, 'server')
    changed = normalize_server(new_server) != normalize_server(server) or listener is None
    server = new_server
    auto_switch = obs.obs_data_get_bool(settings, 'auto_switch')
    break_only = obs.obs_data_get_bool(settings, 'break_only')
    main_scene = obs.obs_data_get_string(settings, 'main_scene') or MAIN_SCENE
    break_scene = obs.obs_data_get_string(settings, 'break_scene') or BREAK_SCENE
    intro_scene = obs.obs_data_get_string(settings, 'intro_scene') or INTRO_SCENE
    black_scene = obs.obs_data_get_string(settings, 'black_scene') or BLACK_SCENE
    credits_file = obs.obs_data_get_string(settings, 'credits_file') or CREDITS_FILE
    applied = None
    saved_scene = None
    last_scene = ''
    times_mem.update(started=None, done=False, cue_at=0)
    if changed:
        start_listener()


def script_load(settings):
    obs.obs_frontend_add_event_callback(on_event)
    obs.timer_add(tick, POLL_MS)


def script_unload():
    obs.timer_remove(tick)
    obs.obs_frontend_remove_event_callback(on_event)
    stop_listener()
