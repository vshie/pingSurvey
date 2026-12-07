from flask import Flask, send_file, jsonify, request, Response
import requests
import csv
import time
import threading
import math
from datetime import datetime, timezone
import json
import os
import hashlib
import shutil
import re

# Post-mission processing needs numpy/scipy/contourpy/Pillow from the base image. Import it
# defensively so live surveying still works on an image built without them.
try:
    import contour_processing
    _contour_import_error = None
except ImportError as e:
    contour_processing = None
    _contour_import_error = str(e)
    print(f"Post-mission processing unavailable: {e}")

VERSION = "1.3.0-beta.1"

# Logs live on the BlueOS host bind mount; overridable for local development.
LOGS_DIR = os.environ.get('PING_SURVEY_LOGS_DIR', '/app/logs')
PROCESSED_DIR = os.path.join(LOGS_DIR, 'processed')
# Interface Tour outputs: kept apart so the tour never replaces the user's latest GeoTIFF.
TOUR_DIR = os.path.join(LOGS_DIR, 'processed_tour')

import tides
tide_service = tides.TideService(os.path.join(LOGS_DIR, 'tides'))

# Offline map tile caching - store in external file system alongside logs
OFFLINE_MAPS_DIR = os.path.join(LOGS_DIR, 'offline_maps')
TILE_CACHE_SIZE_LIMIT = 5 * 1024 * 1024 * 1024  # 5GB cache limit

# Performance optimization: Global state to avoid redundant operations
_offline_maps_dir_verified = False
_system_id_cache = None
_system_id_detected = False     # False when _system_id_cache is only the default of 1
_distance_ids_cache = None
_distance_source = None          # the ping_setup source dict behind _distance_ids_cache
_distance_checked_at = 0         # when a depth source was last looked for (none found yet)
_urls_cache = None
_cache_size_bytes = 0
_cache_size_last_check = 0


def _forget_distance_sensor():
    """Choose the depth source again on the next logged row."""
    global _distance_ids_cache, _distance_source, _distance_checked_at, _urls_cache
    _distance_ids_cache = None
    _distance_source = None
    _distance_checked_at = 0
    _urls_cache = None


import cockpit_link
import data_sharing
import ping_setup
import sonar_watchdog
# Finds how the Ping is connected and fixes what it can (see ping_setup.py).
ping_check = ping_setup.PingSetup(on_change=_forget_distance_sensor)
sonar = sonar_watchdog.SonarWatchdog(on_redetected=_forget_distance_sensor,
                                     check_setup=lambda: ping_check.check(apply_auto=True, wait=True))
_CACHE_SIZE_CHECK_INTERVAL = 60  # Only recalculate cache size every 60 seconds

# Map tile sources
MAP_SOURCES = {
    'arcgis': {
        'name': 'Esri World Imagery',
        'url': 'https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
        'attribution': '&copy; <a href="https://www.esri.com/">Esri</a> — Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community'
    }
}

print("Ping Survey Extension initializing...")
print(f"Offline map tiles: {OFFLINE_MAPS_DIR} (limit: {TILE_CACHE_SIZE_LIMIT / (1024**3):.1f} GB)")
app = Flask(__name__, static_url_path="/static", static_folder="static")

# Thread lock for global state
_state_lock = threading.Lock()

logging_active = False
# Incremented on every start, so a logger thread from a previous session (still finishing its last
# iteration after a quick stop/start) exits instead of logging alongside the new one.
_log_session = 0
simulation_active = False
_sim_session = 0     # the same, for simulation playback
_sim_publish = True  # draw playback on Cockpit's maps (not for the Interface Tour's examples)
simulation_index = 0
simulation_data = []
base_url = f'{sonar_watchdog.BLUEOS}/mavlink2rest/mavlink'
log_rate = 2  # Desired rate in Hz
simulation_speed = 5  # Playback speed multiplier
simulation_file = os.path.join(LOGS_DIR, 'simulation.csv')

data = []
row_counter = 0
feedback_interval = 5  # Define the feedback interval (in seconds)
current_log_file = None  # Will be set when logging starts

def ensure_logs_dir():
    """Ensure the logs directory exists."""
    logs_dir = LOGS_DIR
    print(f"Ensuring logs directory exists: {logs_dir}")
    
    try:
        if not os.path.exists(logs_dir):
            print(f"Creating logs directory: {logs_dir}")
            os.makedirs(logs_dir, exist_ok=True)
        else:
            print(f"Logs directory already exists: {logs_dir}")
        
        # Check if we can write to the directory
        test_file = os.path.join(logs_dir, '.test_write')
        with open(test_file, 'w') as f:
            f.write('test')
        os.remove(test_file)
        print(f"✓ Write access confirmed for logs directory")
        
        # List contents to verify
        contents = os.listdir(logs_dir)
        print(f"Logs directory contents: {contents}")
        
    except Exception as e:
        print(f"⚠ Warning: Cannot access logs directory: {e}")
        print(f"  This may be due to volume mount issues on BlueOS")
        print(f"  Expected mount: /usr/blueos/extensions/ping-survey:/app/logs")
        print(f"  Logs will not be saved. Check BlueOS volume configuration.")
        return False
    
    return True

def generate_log_filename():
    """Generate a timestamped log filename."""
    timestamp = datetime.now()
    date_str = timestamp.strftime('%Y-%m-%d')
    time_str = timestamp.strftime('%H-%M-%S')
    return os.path.join(LOGS_DIR, f'ping_survey_{date_str}_{time_str}.csv')

def ensure_offline_maps_dir():
    """Ensure the offline maps directory exists."""
    global _offline_maps_dir_verified
    
    # Skip if already verified
    if _offline_maps_dir_verified:
        return True
    
    if not os.path.exists(OFFLINE_MAPS_DIR):
        os.makedirs(OFFLINE_MAPS_DIR, exist_ok=True)
        print(f"Created offline maps directory: {OFFLINE_MAPS_DIR}")
    else:
        print(f"Using existing offline maps directory: {OFFLINE_MAPS_DIR}")
    
    # Check if we can write to the directory
    try:
        test_file = os.path.join(OFFLINE_MAPS_DIR, '.test_write')
        with open(test_file, 'w') as f:
            f.write('test')
        os.remove(test_file)
        print(f"✓ Write access confirmed for offline maps directory")
        _offline_maps_dir_verified = True
        return True
    except Exception as e:
        print(f"⚠ Warning: Cannot write to offline maps directory: {e}")
        print(f"  Tiles will not be cached. Check file system permissions.")
        return False

def get_tile_cache_path(z, x, y):
    """Get the cache file path for a specific tile."""
    tile_hash = hashlib.md5(f"{z}_{x}_{y}".encode()).hexdigest()
    return os.path.join(OFFLINE_MAPS_DIR, f"{tile_hash}.png")

def is_tile_cached(z, x, y):
    """Check if a tile is cached locally."""
    cache_path = get_tile_cache_path(z, x, y)
    return os.path.exists(cache_path)

def _get_cache_size():
    """Get the cache size, recalculating only periodically."""
    global _cache_size_bytes, _cache_size_last_check
    now = time.time()
    if now - _cache_size_last_check > _CACHE_SIZE_CHECK_INTERVAL:
        if os.path.exists(OFFLINE_MAPS_DIR):
            _cache_size_bytes = sum(
                os.path.getsize(os.path.join(OFFLINE_MAPS_DIR, f))
                for f in os.listdir(OFFLINE_MAPS_DIR) if f.endswith('.png')
            )
        else:
            _cache_size_bytes = 0
        _cache_size_last_check = now
    return _cache_size_bytes

def cache_tile(z, x, y, tile_data):
    """Cache a tile locally."""
    global _cache_size_bytes
    if z < 17:  # Only cache high zoom levels (17-19) to save space
        return
    
    try:
        if not ensure_offline_maps_dir():
            return
            
        cache_path = get_tile_cache_path(z, x, y)
        
        if os.path.exists(cache_path):
            return
        
        # Check cache size limit periodically
        if _get_cache_size() > TILE_CACHE_SIZE_LIMIT:
            files = [(f, os.path.getmtime(os.path.join(OFFLINE_MAPS_DIR, f))) 
                    for f in os.listdir(OFFLINE_MAPS_DIR) if f.endswith('.png')]
            files.sort(key=lambda x: x[1])
            files_to_remove = files[:max(1, len(files) // 10)]
            removed_size = 0
            for f, _ in files_to_remove:
                fpath = os.path.join(OFFLINE_MAPS_DIR, f)
                removed_size += os.path.getsize(fpath)
                os.remove(fpath)
            _cache_size_bytes -= removed_size
            print(f"Cleaned up {len(files_to_remove)} old cached tiles")
        
        with open(cache_path, 'wb') as f:
            f.write(tile_data)
        _cache_size_bytes += len(tile_data)
        
        store_tile_metadata(z, x, y)
        
    except Exception as e:
        print(f"Error caching tile: {e}")

def store_tile_metadata(z, x, y):
    """Store metadata about cached tiles for recent area tracking."""
    try:
        # Convert tile coordinates to lat/lon
        lat, lon = tile_to_lat_lon(z, x, y)
        
        metadata_file = os.path.join(OFFLINE_MAPS_DIR, 'recent_tiles.json')
        metadata = []
        
        # Load existing metadata
        if os.path.exists(metadata_file):
            try:
                with open(metadata_file, 'r') as f:
                    metadata = json.load(f)
            except (json.JSONDecodeError, IOError):
                metadata = []
        
        # Add new tile info
        tile_info = {
            'z': z,
            'x': x,
            'y': y,
            'lat': lat,
            'lon': lon,
            'timestamp': time.time()
        }
        
        # Remove duplicate entries for same tile
        metadata = [t for t in metadata if not (t['z'] == z and t['x'] == x and t['y'] == y)]
        
        # Add new entry
        metadata.append(tile_info)
        
        # Keep only last 100 entries to prevent file from growing too large
        if len(metadata) > 100:
            metadata = metadata[-100:]
        
        # Save metadata
        with open(metadata_file, 'w') as f:
            json.dump(metadata, f)
            
    except Exception as e:
        print(f"Error storing tile metadata: {e}")

def tile_to_lat_lon(z, x, y):
    """Convert tile coordinates to latitude/longitude."""
    n = 2.0 ** z
    lon_deg = x / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * y / n)))
    lat_deg = math.degrees(lat_rad)
    return lat_deg, lon_deg

def get_cached_tile(z, x, y):
    """Get a cached tile if it exists."""
    if not is_tile_cached(z, x, y):
        return None
    
    try:
        cache_path = get_tile_cache_path(z, x, y)
        with open(cache_path, 'rb') as f:
            return f.read()
    except Exception as e:
        print(f"Error reading cached tile: {e}")
        return None

def _probe_system_id_via_gps(max_vehicle_id=100):
    """Probe GLOBAL_POSITION_INT across vehicle IDs to find a live system ID."""
    for candidate_id in range(1, max_vehicle_id + 1):
        try:
            r = requests.get(
                f"{base_url}/vehicles/{candidate_id}/components/1/messages/GLOBAL_POSITION_INT",
                timeout=0.75)
            if r.status_code == 200:
                payload = r.json()
                if isinstance(payload, dict) and ("message" in payload or "time_boot_ms" in payload):
                    print(f"Detected system ID by probing GPS: {candidate_id}")
                    return candidate_id
        except Exception:
            pass
    return None


def get_system_id():
    """Detect the correct system ID by checking available vehicles and their autopilot types."""
    global _system_id_cache, _system_id_detected
    
    # Return cached value if available
    if _system_id_cache is not None:
        return _system_id_cache
    
    try:
        response = requests.get(f"{base_url}/vehicles", timeout=5)
        if response.status_code == 200:
            vehicles = response.json()
            if vehicles and len(vehicles) > 0:
                # Get vehicle info for each ID
                for vehicle_id in vehicles:
                    vehicle_info = requests.get(f"{base_url}/vehicles/{vehicle_id}/info", timeout=5)
                    if vehicle_info.status_code == 200:
                        info = vehicle_info.json()
                        # Check if this is a valid autopilot
                        autopilot_type = info.get("autopilot", {}).get("type")
                        valid_autopilots = [
                            "MAV_AUTOPILOT_GENERIC", 
                            "MAV_AUTOPILOT_ARDUPILOTMEGA",
                            "MAV_AUTOPILOT_PX4"
                        ]
                        if autopilot_type in valid_autopilots:
                            print(f"Found valid autopilot: {autopilot_type} with system ID: {vehicle_id}")
                            _system_id_cache = vehicle_id
                            _system_id_detected = True
                            return vehicle_id
                print("Warning: No valid autopilot found; probing GLOBAL_POSITION_INT across vehicle IDs...")
        # Fallback: probe GLOBAL_POSITION_INT across vehicle IDs. Handles setups where
        # /vehicles/<id>/info does not report a recognized autopilot type.
        probed = _probe_system_id_via_gps()
        if probed is not None:
            _system_id_cache = probed
            _system_id_detected = True
            return probed
        print("Warning: Could not detect system ID, using default value of 1")
        _system_id_cache = 1
        return 1
    except Exception as e:
        print(f"Warning: Error detecting system ID: {e}; probing GLOBAL_POSITION_INT as fallback...")
        try:
            probed = _probe_system_id_via_gps()
            if probed is not None:
                _system_id_cache = probed
                _system_id_detected = True
                return probed
        except Exception:
            pass
        print("Using default system ID of 1")
        _system_id_cache = 1
        return 1

def get_distance_sensor_ids():
    """(system id, component id) of the DISTANCE_SENSOR to log.

    Chosen from everything mavlink2rest has (ping_setup.choose_source): a live, downward reading, from the
    BlueOS Ping service if it sends one, else from the autopilot (a Ping wired to it). Until one is live,
    the autopilot's id with component 194 stands in, and it is looked for again every few seconds.
    """
    global _distance_ids_cache, _distance_source, _distance_checked_at
    if _distance_ids_cache is not None:
        return _distance_ids_cache
    if time.time() - _distance_checked_at >= 5:
        _distance_checked_at = time.time()
        try:
            source = ping_setup.choose_source(ping_setup.depth_sources(ping_setup.vehicles_tree()))
        except Exception as e:
            print(f"Warning: could not look for a depth source: {e}")
            source = None
        if source:
            print(f"Depth from {'the BlueOS Ping service' if source['kind'] == 'blueos_ping' else 'the autopilot'}: "
                  f"system {source['system']}, component {source['component']} ({source['hz']} Hz)")
            _distance_source = source
            _distance_ids_cache = (source['system'], source['component'])
            return _distance_ids_cache
    return (get_system_id(), 194)

def get_urls():
    """Get the correct URLs based on the detected nav and distance-sensor IDs."""
    global _urls_cache
    
    # Return cached URLs if available
    if _urls_cache is not None:
        return _urls_cache
    
    nav_id = get_system_id()
    distance_vehicle, distance_component = get_distance_sensor_ids()
    urls = {
        'distance': f"{base_url}/vehicles/{distance_vehicle}/components/{distance_component}/messages/DISTANCE_SENSOR",
        'gps': f"{base_url}/vehicles/{nav_id}/components/1/messages/GLOBAL_POSITION_INT",
        'yaw': f"{base_url}/vehicles/{nav_id}/components/1/messages/ATTITUDE"
    }
    if _distance_ids_cache is not None:      # keep looking for a depth source until one is found
        _urls_cache = urls
    return urls

def main(session):
    global row_counter
    global data
    global current_log_file
    print("main started")

    # Ensure logs directory exists
    ensure_logs_dir()

    # Generate new log file name for this session
    log_file = current_log_file = generate_log_filename()
    print(f"Logging to: {log_file}")
    
    # Get the correct URLs based on system ID
    urls = get_urls()
    print(f"Using system ID: {get_system_id()}")
    sonar.start_session()
    # Check how the Ping is connected and apply the harmless fixes (e.g. switch on the BlueOS Ping
    # service's MAVLink output, ask the autopilot for depth 5 times a second); again every minute, since
    # the autopilot forgets the faster rate when it restarts.
    ping_check.check(apply_auto=True)
    last_setup_check = time.time()
    depth_stale_since = None

    while logging_active and session == _log_session: # Main loop for logging data
        urls = get_urls()  # cached once a depth source is found; chosen again if it goes quiet
        if time.time() - last_setup_check > 60:
            ping_check.check(apply_auto=True)
            last_setup_check = time.time()
        # Timeouts keep one stalled mavlink2rest request from freezing the log.
        try:
            distance_response = requests.get(urls['distance'], timeout=2)
            gps_response = requests.get(urls['gps'], timeout=2)
            yaw_response = requests.get(urls['yaw'], timeout=2)
        except requests.RequestException as e:
            print(f"Warning: mavlink2rest request failed: {e}")
            time.sleep(1 / log_rate)
            continue
        
        # Check if GPS and yaw data are available (required)
        if gps_response.status_code == 200 and yaw_response.status_code == 200:
            try:
                gps_json = gps_response.json()
                yaw_json = yaw_response.json()
                gps_data = gps_json['message']
                yaw_data = yaw_json['message']
                
                # Handle distance sensor data (optional)
                distance_data = None
                distance_json = None
                if distance_response.status_code == 200:
                    try:
                        distance_json = distance_response.json()
                        distance_data = distance_json['message']
                    except json.JSONDecodeError as e:
                        print(f"Warning: Error decoding distance sensor JSON response: {distance_response.text}")
                        distance_data = None
                        distance_json = None
                else:
                    print(f"Warning: Distance sensor not available (status: {distance_response.status_code})")
                
            except json.JSONDecodeError as e:
                print(f"Error decoding JSON response:")
                print(f"GPS response: {gps_response.text}")
                print(f"Yaw response: {yaw_response.text}")
                print(f"Distance response: {distance_response.text}")
                raise e

            # Compute position/depth delta time using mavlink2rest reception timestamps.
            # Both last_update values are on the companion computer's wall clock,
            # so the delta is meaningful even though GPS and sonar are different components.
            position_depth_delta_ms = -1
            if distance_json is not None:
                try:
                    gps_last = datetime.fromisoformat(gps_json['status']['time']['last_update'])
                    dist_last = datetime.fromisoformat(distance_json['status']['time']['last_update'])
                    position_depth_delta_ms = round(abs((gps_last - dist_last).total_seconds() * 1000), 1)
                except (KeyError, ValueError) as e:
                    print(f"Warning: Could not compute position/depth delta: {e}")

            column_labels = ['Unix Timestamp', 'Date', 'Time','Depth (cm)', 'Confidence (%)', 'Vessel heading (deg)', 'Roll (deg)', 'Pitch (deg)', 'Latitude', 'Longitude', 'Altitude (m)', 'Pos/Depth Delta (ms)']
            timestamp = int(time.time() * 1000)
            dt = datetime.fromtimestamp(timestamp / 1000)
            unix_timestamp = timestamp
            timenow = dt.strftime('%H:%M:%S')
            date = dt.strftime('%m/%d/%y')
            # Handle distance data (use default values if not available)
            if distance_data is not None:
                distance = distance_data['current_distance']
                confidence = distance_data['signal_quality']
            else:
                distance = 0
                confidence = 0
            # Yaw
            yawRad = yaw_data['yaw']
            yawDeg = math.degrees(yawRad)
            yaw = round(((yawDeg + 360) % 360),2)
            # Roll
            rollRad = yaw_data['roll']
            rollDeg = math.degrees(rollRad)
            roll = round(((rollDeg + 360) % 360),2)
            # Pitch
            pitchRad = yaw_data['pitch']
            pitchDeg = math.degrees(pitchRad)
            pitch = round(((pitchDeg + 360) % 360),2)
            # Coordinates
            latitude = gps_data['lat'] / 1e7
            longitude = gps_data['lon'] / 1e7
            altitude = gps_data['alt'] / 1000  # GLOBAL_POSITION_INT.alt is in mm
            row = [unix_timestamp, date, timenow, distance, confidence, yaw, roll, pitch, latitude, longitude, altitude, position_depth_delta_ms]
            sonar.record_row(distance_json, distance)
            # The chosen depth source has gone quiet for 5 s: choose again (the Ping may now reach us
            # another way, e.g. after the BlueOS Ping service restarted).
            age = sonar_watchdog.distance_age_s(distance_json) if distance_json is not None else None
            if age is not None and age <= sonar_watchdog.STALE_AFTER_S:
                depth_stale_since = None
            elif depth_stale_since is None:
                depth_stale_since = time.time()
            elif _distance_ids_cache is not None and time.time() - depth_stale_since > 5:
                _forget_distance_sensor()
                depth_stale_since = None
            with _state_lock:
                data = row
            _live_sounding(row)
            with open(log_file, 'a', newline='') as csvfile:
                writer = csv.writer(csvfile)
                if csvfile.tell() == 0:
                    writer.writerow(column_labels)
                writer.writerow(row)
                row_counter += 1

        else:
            # Print an error message if any of the required requests were unsuccessful
            if gps_response.status_code != 200:
                print(f"Error: GPS Data - {gps_response.status_code} - {gps_response.reason}")
            if yaw_response.status_code != 200:
                print(f"Error: Attitude Data - {yaw_response.status_code} - {yaw_response.reason}")
            if distance_response.status_code != 200:
                print(f"Warning: Distance sensor not available - {distance_response.status_code} - {distance_response.reason}")

        if row_counter % (log_rate * feedback_interval) == 0:
            print(f"Rows added to CSV: {row_counter}")
                
        time.sleep(1 / log_rate)

@app.route('/')
def home():
    return app.send_static_file("index.html")

@app.route('/widget')
def widget():
    return app.send_static_file("widget.html")

def _run_logger(session):
    try:
        main(session)
    finally:
        # A newer session has already started its own watchdog session; leave it running.
        if session == _log_session:
            sonar.stop_session()


@app.route('/start')
def start_logging():
    global logging_active, _log_session
    with _state_lock:
        if not logging_active:
            logging_active = True
            _log_session += 1
            _live_start()
            thread = threading.Thread(target=_run_logger, args=(_log_session,), daemon=True)
            thread.start()
    return 'Started'

@app.route('/stop')
def stop_logging():
    global logging_active
    with _state_lock:
        logging_active = False
    return 'Stopped'

def _load_simulation_rows(path):
    """A log's rows padded to the current 12-column format, for playback."""
    rows = []
    with open(path, 'r', newline='') as csvfile:
        reader = csv.reader(csvfile)
        next(reader, None)  # Skip header
        for row in reader:
            if len(row) >= 8:
                # Pad old format (8 columns) to 11-column format
                if len(row) < 11:
                    row.insert(6, "0")  # Roll
                    row.insert(7, "0")  # Pitch
                    row.append("0")     # Altitude
                # Pad 11-column format to 12 columns
                if len(row) < 12:
                    row.append("-1")    # Pos/Depth Delta (ms) unknown
                rows.append(row)
    return rows


@app.route('/start_simulation')
def start_simulation():
    """Play back simulation.csv, or the log named by ?file= (e.g. an example survey in the Interface Tour)."""
    global simulation_active, simulation_data, simulation_index, logging_active, data, _sim_session, _sim_publish

    with _state_lock:
        # Stop normal logging if it's running
        if logging_active:
            logging_active = False

    name = request.args.get('file')
    path = _safe_path(LOGS_DIR, name, ('.csv',)) if name else simulation_file
    if path is None or not os.path.exists(path):
        return jsonify({"success": False, "message": f"Simulation file not found: {name or simulation_file}"})
    try:
        rows = _load_simulation_rows(path)
    except Exception as e:
        print(f"Simulation error: {str(e)}")
        return jsonify({"success": False, "message": f"Error loading simulation file: {str(e)}"})
    if not rows:
        return jsonify({"success": False, "message": "Simulation file is empty or invalid format."})
    start = 0
    if request.args.get('skip_warmup'):
        # Logs begin with the sonar settling (very low confidence, nonsense depths): start at the first
        # confident sounding instead.
        def _confident(row):
            try:
                return float(row[4]) >= 90
            except (IndexError, ValueError):
                return False
        start = next((i for i, row in enumerate(rows) if _confident(row)), 0)

    with _state_lock:
        simulation_data = rows
        simulation_active = True
        simulation_index = start
        data = rows[start]
        # A playback loop from before (still running, or finishing after a quick stop) sees the new
        # session and exits, so only one loop ever plays.
        _sim_session += 1
        session = _sim_session
        _sim_publish = not request.args.get('quiet')
    if _sim_publish:
        _live_start()
    threading.Thread(target=simulation_loop, args=(session,), daemon=True).start()
    return jsonify({"success": True, "data_rows": len(rows),
                    "message": f"Loaded {len(rows)} rows from {os.path.basename(path)}"})

def simulation_loop(session):
    global simulation_active, simulation_data, simulation_index, data
    
    while simulation_active and session == _sim_session:
        if simulation_index < len(simulation_data):
            try:
                current_row = simulation_data[simulation_index]
                if len(current_row) >= 12:
                    with _state_lock:
                        data = current_row
                elif len(current_row) >= 11:
                    padded_row = list(current_row)
                    padded_row.append("-1")    # Pos/Depth Delta (ms) unknown
                    with _state_lock:
                        data = padded_row
                elif len(current_row) >= 8:
                    padded_row = list(current_row)
                    padded_row.insert(6, "0")  # Roll
                    padded_row.insert(7, "0")  # Pitch
                    padded_row.append("0")     # Altitude
                    padded_row.append("-1")    # Pos/Depth Delta (ms) unknown
                    with _state_lock:
                        data = padded_row
                if _sim_publish:
                    _live_sounding(current_row)

                with _state_lock:
                    simulation_index = (simulation_index + 1) % len(simulation_data)
                # The playback loops, so each pass starts a fresh live survey instead of drawing over the last.
                if simulation_index == 0 and _sim_publish:
                    _live_start()
            except Exception as e:
                print(f"Error in simulation loop: {str(e)}")
                with _state_lock:
                    simulation_index = (simulation_index + 1) % len(simulation_data)
        
        time.sleep((1 / log_rate) / simulation_speed)

@app.route('/stop_simulation')
def stop_simulation():
    global simulation_active
    with _state_lock:
        simulation_active = False
    return jsonify({"success": True, "message": "Simulation stopped"})

@app.route('/simulation_status')
def simulation_status():
    return jsonify({
        "simulation_active": simulation_active,
        "data_rows": len(simulation_data) if simulation_data else 0,
        "current_index": simulation_index
    })

@app.route('/register_service')
def servicenames():
    return '''
    {"name": "Simple Ping Survey",
    "description": "This extension makes it easy to record data from the Ping sonar and gps onboard the vehicle, keeping a poor communications link from interfering with the quality of collected survey data. When connected, the extension displays a data preview that is intended to aide in survey grid spacing determination while logging at 2Hz. Happy motoring!",
    "icon": "mdi-map-plus",
    "company": "Blue Robotics",
    "version": "''' + VERSION + '''",
    "webpage": "https://github.com/vshie/pingSurvey",
    "api": "https://github.com/bluerobotics/BlueOS-docker",
    "works_in_relative_paths": true,
    "extras": {"cockpit": "/cockpit_extras.json"}}
    '''


@app.route('/cockpit_extras.json')
def cockpit_extras():
    """Features this extension offers Cockpit: its widget, and the socket that puts surveys on Cockpit's maps."""
    extras = {
        "targetCockpitApiVersion": "1.0.0",
        "targetSystem": "Cockpit",
        "widgets": [{
            "name": "Ping Survey",
            "iframeUrl": "/widget",
            "iconUrl": "/static/BB.png",
            "useExtensionPathAsBaseUrl": True,
        }],
    }
    if cockpit.available:
        extras["webSockets"] = [{"name": "Survey maps", "path": "/cockpit_ws"}]
    return jsonify(extras)
    

@app.route('/download')
def download_file():
    """Download the current log file."""
    global current_log_file
    if current_log_file and os.path.exists(current_log_file):
        # Flask 3: use max_age instead of cache_timeout
        return send_file(current_log_file, as_attachment=True, max_age=0)
    else:
        return jsonify({'error': 'No log file available'}), 404



@app.route('/data')
def get_data():
    global data
    with _state_lock:
        # Return empty array if no data has been collected yet
        if not data or len(data) == 0:
            return jsonify([])
        return jsonify(list(data))

@app.route('/tiles/<int:z>/<int:x>/<int:y>.png')
def serve_tile(z, x, y):
    """Serve map tiles with offline caching support."""
    try:
        # Get the map source from query parameter, default to 'arcgis' (Esri)
        map_source = request.args.get('source', 'arcgis')
        if map_source not in MAP_SOURCES:
            map_source = 'arcgis'  # Fallback to Esri if invalid source
        
        # First check if we have the tile cached (fast path)
        cached_tile = get_cached_tile(z, x, y)
        if cached_tile:
            return Response(cached_tile, mimetype='image/png')
        
        # If not cached, try to fetch from the selected map source
        source_config = MAP_SOURCES[map_source]
        tile_url = source_config['url'].format(x=x, y=y, z=z)
        
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Accept': 'image/png,image/*,*/*;q=0.8',
        }
        
        response = requests.get(tile_url, timeout=10, headers=headers)
        
        if response.status_code == 200:
            tile_data = response.content
            cache_tile(z, x, y, tile_data)
            return Response(tile_data, mimetype='image/png')
        else:
            return Response(status=404)
            
    except Exception as e:
        print(f"Error serving tile {z}/{x}/{y}: {e}")
        return Response(status=500)

@app.route('/cache_stats')
def cache_stats():
    """Get offline cache statistics."""
    try:
        ensure_offline_maps_dir()
        
        if not os.path.exists(OFFLINE_MAPS_DIR):
            return jsonify({
                'cached_tiles': 0,
                'cache_size_mb': 0,
                'cache_limit_mb': TILE_CACHE_SIZE_LIMIT / (1024 * 1024),
                'cache_location': OFFLINE_MAPS_DIR
            })
        
        files = [f for f in os.listdir(OFFLINE_MAPS_DIR) if f.endswith('.png')]
        total_size = sum(os.path.getsize(os.path.join(OFFLINE_MAPS_DIR, f)) for f in files)
        
        stats = {
            'cached_tiles': len(files),
            'cache_size_mb': round(total_size / (1024 * 1024), 2),
            'cache_limit_mb': round(TILE_CACHE_SIZE_LIMIT / (1024 * 1024), 2),
            'cache_location': OFFLINE_MAPS_DIR
        }
        
        return jsonify(stats)
        
    except Exception as e:
        print(f"Error getting cache stats: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/clear_cache')
def clear_cache():
    """Clear the offline tile cache."""
    try:
        if os.path.exists(OFFLINE_MAPS_DIR):
            files = [f for f in os.listdir(OFFLINE_MAPS_DIR) if f.endswith('.png')]
            for f in files:
                os.remove(os.path.join(OFFLINE_MAPS_DIR, f))
            
            # Also clear metadata file
            metadata_file = os.path.join(OFFLINE_MAPS_DIR, 'recent_tiles.json')
            if os.path.exists(metadata_file):
                os.remove(metadata_file)
            
            print(f"Cleared {len(files)} cached tiles and metadata")
            return jsonify({'message': f'Cleared {len(files)} cached tiles and metadata'})
        else:
            return jsonify({'message': 'No cache to clear'})
            
    except Exception as e:
        print(f"Error clearing cache: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/map_sources')
def get_map_sources():
    """Get available map sources."""
    try:
        return jsonify(MAP_SOURCES)
    except Exception as e:
        print(f"Error getting map sources: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/tile_cached/<int:z>/<int:x>/<int:y>')
def check_tile_cached(z, x, y):
    """Check if a specific tile is already cached."""
    try:
        cached = is_tile_cached(z, x, y)
        return jsonify({'cached': cached})
    except Exception as e:
        print(f"Error checking if tile is cached: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/recent_cached_area')
def get_recent_cached_area():
    """Get the most recently cached tile area to center the map on."""
    try:
        ensure_offline_maps_dir()
        
        if not os.path.exists(OFFLINE_MAPS_DIR):
            return jsonify({
                'has_cached_tiles': False,
                'center_lat': 9.2,
                'center_lon': -133,
                'zoom': 10
            })
        
        # Get all cached tile files
        files = [f for f in os.listdir(OFFLINE_MAPS_DIR) if f.endswith('.png')]
        
        if not files:
            return jsonify({
                'has_cached_tiles': False,
                'center_lat': 9.2,
                'center_lon': -133,
                'zoom': 10
            })
        
        # Find the most recently modified file
        latest_file = max(files, key=lambda f: os.path.getmtime(os.path.join(OFFLINE_MAPS_DIR, f)))
        latest_time = os.path.getmtime(os.path.join(OFFLINE_MAPS_DIR, latest_file))
        
        # Extract coordinates from filename (hash format)
        # We need to reverse-engineer the hash to get coordinates
        # For now, we'll use a different approach - store metadata
        
        # Look for metadata file with recent tile info
        metadata_file = os.path.join(OFFLINE_MAPS_DIR, 'recent_tiles.json')
        if os.path.exists(metadata_file):
            try:
                with open(metadata_file, 'r') as f:
                    metadata = json.load(f)
                    if metadata and len(metadata) > 0:
                        # Get the most recent tile info
                        latest_tile = metadata[-1]  # Assuming it's stored in order
                        return jsonify({
                            'has_cached_tiles': True,
                            'center_lat': latest_tile['lat'],
                            'center_lon': latest_tile['lon'],
                            'zoom': latest_tile['z'],
                            'cached_tiles_count': len(files)
                        })
            except Exception as e:
                print(f"Error reading metadata: {e}")
        
        # Fallback: return default coordinates
        return jsonify({
            'has_cached_tiles': True,
            'center_lat': 9.2,
            'center_lon': -133,
            'zoom': 10,
            'cached_tiles_count': len(files)
        })
        
    except Exception as e:
        print(f"Error getting recent cached area: {e}")
        return jsonify({
            'has_cached_tiles': False,
            'center_lat': 9.2,
            'center_lon': -133,
            'zoom': 10
        })

@app.route('/status', methods=['GET'])
def status():
    with _state_lock:
        state = {"logging_active": logging_active, "simulation_active": simulation_active}
    state["sonar"] = sonar.status()
    # The latest Ping setup check's main problem, so the banners can say what is actually wrong
    diagnosis = ping_check.status()['diagnosis'] or {}
    state["sonar"]["setup_problem"] = next((p for p in diagnosis.get('problems', []) if p['level'] == 'error'), None)
    return state


@app.route('/sonar_check')
def sonar_check():
    """Is BlueOS detecting the Ping, and is live DISTANCE_SENSOR data arriving? Works while idle."""
    sensors, error = sonar_watchdog.ping_service_sensors()
    age = None
    try:
        response = requests.get(get_urls()['distance'], timeout=3)
        if response.status_code == 200:
            age = sonar_watchdog.distance_age_s(response.json())
    except Exception:
        pass
    diagnosis = ping_check.status()['diagnosis'] or {}
    return jsonify({
        'ping_service_error': error,
        'sensors': sensors,
        'distance_age_s': None if age is None else round(age, 1),
        'receiving': age is not None and age <= sonar_watchdog.STALE_AFTER_S,
        'redetect': sonar.status()['redetect'],
        # From the latest Ping setup check, so the banner can name the actual problem
        'setup': diagnosis.get('setup'),
        'setup_problem': next((p for p in diagnosis.get('problems', []) if p['level'] == 'error'), None),
    })


@app.route('/ping_setup')
def ping_setup_status():
    """How the Ping is connected, what's wrong and the fixes (runs a check first if none has run yet)."""
    status = ping_check.status()
    if status['diagnosis'] is None:
        ping_check.check(apply_auto=True, wait=True)
        status = ping_check.status()
    return jsonify(status)


@app.route('/ping_setup/check', methods=['POST'])
def ping_setup_check():
    """Check again now, applying the harmless fixes."""
    ping_check.check(apply_auto=True, wait=True)
    return jsonify(ping_check.status())


@app.route('/ping_setup/fix', methods=['POST'])
def ping_setup_fix():
    """Apply a confirmed fix (changes autopilot parameters and restarts it; refused while armed)."""
    fix_id = str((request.get_json(silent=True) or {}).get('id') or '')
    started = ping_check.apply_fix(fix_id)
    return jsonify(ping_check.status()), (202 if started else 409)


def _initial_ping_check():
    time.sleep(15)          # let BlueOS and the autopilot settle after a boot
    ping_check.check(apply_auto=True)


threading.Thread(target=_initial_ping_check, daemon=True).start()


@app.route('/sonar_redetect', methods=['POST'])
def sonar_redetect():
    """Ask BlueOS to look for the Ping again (restarts its Ping service if no Ping is detected)."""
    started = sonar.redetect()
    return jsonify({'started': started, 'redetect': sonar.status()['redetect']}), (202 if started else 409)

@app.route('/log_files')
def list_log_files():
    """List available CSV log files."""
    logs_dir = LOGS_DIR
    if not os.path.exists(logs_dir):
        return jsonify({'files': []})
    
    files = []
    for f in os.listdir(logs_dir):
        if f.endswith('.csv') and f != 'simulation.csv':
            fpath = os.path.join(logs_dir, f)
            files.append({
                'filename': f,
                'path': fpath,
                'size_mb': round(os.path.getsize(fpath) / (1024 * 1024), 2),
                'size_bytes': os.path.getsize(fpath),
                'modified': os.path.getmtime(fpath)
            })
    files.sort(key=lambda f: f['modified'], reverse=True)
    return jsonify({'files': files})


# ---------------------------------------------------------------------------
# Post-mission processing
# ---------------------------------------------------------------------------

MAX_PREVIEW_POINTS = 20000


def _safe_path(directory, filename, extensions):
    """Resolve filename inside directory, rejecting traversal and unexpected types.

    Names are matched as-is (logs downloaded from older versions contain spaces), but
    must be a bare file name that resolves to a file directly inside directory.
    """
    name = filename or ''
    if (not name or name != os.path.basename(name) or '\\' in name or name.startswith('.')
            or '\x00' in name or not name.lower().endswith(extensions)):
        return None
    path = os.path.join(directory, name)
    if os.path.dirname(os.path.realpath(path)) != os.path.realpath(directory):
        return None
    return path if os.path.isfile(path) else None


def _processing_unavailable():
    return jsonify({'error': f'Post-mission processing is unavailable on this image: {_contour_import_error}'}), 503


def _resolve_log_files(names):
    paths = []
    for n in names:
        p = _safe_path(LOGS_DIR, n, ('.csv',))
        if p is None:
            raise ValueError(f"Log file not found: {n}")
        paths.append(p)
    if not paths:
        raise ValueError("Select at least one survey log file")
    return paths


@app.route('/log_file/<path:filename>')
def download_log_file(filename):
    """Download a raw survey CSV by name."""
    path = _safe_path(LOGS_DIR, filename, ('.csv',))
    if path is None:
        return jsonify({'error': 'File not found'}), 404
    return send_file(path, as_attachment=True, max_age=0)


# ---------------------------------------------------------------------------
# Data sharing between vehicles (see data_sharing.py)
# ---------------------------------------------------------------------------

_vehicle_name_cache = {'name': None, 'checked': 0}
_sysid_thread = None


def _vehicle_name():
    """The vehicle's name set in BlueOS, cached (re-checked every minute until it is found)."""
    if _vehicle_name_cache['name'] is None and time.time() - _vehicle_name_cache['checked'] > 60:
        _vehicle_name_cache['checked'] = time.time()
        try:
            name = requests.get(f'{sonar_watchdog.BLUEOS}/beacon/v1.0/vehicle_name', timeout=2).json()
            if isinstance(name, str) and name.strip():
                _vehicle_name_cache['name'] = name.strip()
        except (requests.RequestException, ValueError):
            pass
    return _vehicle_name_cache['name']


_position_cache = {'at': 0, 'value': None}


def _current_position():
    """This vehicle's GPS position and heading for other vehicles' maps, or None without a fix.

    Taken from the latest logged row while recording; otherwise asked from the autopilot (at most once a
    second), so other vehicles can show where this one is even when it isn't recording.
    """
    with _state_lock:
        active = logging_active
        row = list(data)
    if active and len(row) >= 10:
        try:
            lat, lon, heading = float(row[8]), float(row[9]), float(row[5])
            return None if lat == 0 and lon == 0 else {'lat': lat, 'lon': lon, 'heading': round(heading, 1)}
        except (TypeError, ValueError):
            return None
    if not _system_id_detected:
        return None
    if time.time() - _position_cache['at'] < 1:
        return _position_cache['value']
    _position_cache['at'] = time.time()
    value = None
    try:
        m = requests.get(f"{base_url}/vehicles/{_system_id_cache}/components/1/messages/GLOBAL_POSITION_INT",
                         timeout=1).json()['message']
        lat, lon = m['lat'] / 1e7, m['lon'] / 1e7
        if lat or lon:
            hdg = m.get('hdg', 65535)
            value = {'lat': lat, 'lon': lon, 'heading': None if hdg == 65535 else round(hdg / 100, 1)}
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    _position_cache['value'] = value
    return value


def _local_peer_info():
    """What other vehicles see of this one. Never waits for system ID detection."""
    global _sysid_thread
    if _system_id_cache is None and not (_sysid_thread and _sysid_thread.is_alive()):
        _sysid_thread = threading.Thread(target=get_system_id, daemon=True)
        _sysid_thread.start()
    with _state_lock:
        active = logging_active
        row = list(data)
    try:
        log_count = sum(1 for f in os.listdir(LOGS_DIR) if f.endswith('.csv') and f != 'simulation.csv')
    except OSError:
        log_count = 0
    last_fix = None
    if active and len(row) >= 10:
        try:
            last_fix = {'lat': float(row[8]), 'lon': float(row[9]), 'depth_m': round(float(row[3]) / 100, 2)}
        except (TypeError, ValueError):
            pass
    return {
        'app': 'pingsurvey',
        'instance_id': INSTANCE_ID,
        'version': VERSION,
        'sysid': _system_id_cache,
        'sysid_detected': _system_id_detected,
        'vehicle_name': _vehicle_name(),
        'logging_active': active,
        'current_log': os.path.basename(current_log_file) if current_log_file else None,
        'log_count': log_count,
        'last_fix': last_fix,
        'position': _current_position(),
    }


@app.route('/peer_info')
def peer_info():
    """Identifies this vehicle to other vehicles' Data Sharing scans."""
    return jsonify(_local_peer_info())


@app.route('/log_tail')
def log_tail():
    """Complete lines of a log from byte `offset` (default: the log being recorded), for syncing vehicles.

    Returns at most `max` bytes, cut at the last newline. data is the raw bytes decoded as latin-1, so the
    other vehicle can write back exactly the same bytes.
    """
    with _state_lock:
        active = logging_active
    current = os.path.basename(current_log_file) if current_log_file else None
    out = {'logging_active': active, 'current_log': current, 'file': None}
    name = request.args.get('file') or current
    if not name:
        return jsonify(out)
    path = _safe_path(LOGS_DIR, name, ('.csv',))
    if path is None:
        return jsonify(dict(out, error='File not found')), 404
    try:
        offset = max(0, int(request.args.get('offset', 0)))
        limit = min(max(0, int(request.args.get('max', 256 * 1024))), 1024 * 1024)
    except ValueError:
        return jsonify(dict(out, error='offset and max must be whole numbers')), 400
    size = os.path.getsize(path)
    chunk = b''
    if limit and offset < size:
        with open(path, 'rb') as f:
            f.seek(offset)
            chunk = f.read(limit)
        chunk = chunk[:chunk.rfind(b'\n') + 1]     # only complete lines; the rest comes next time
    return jsonify(dict(out, file=name, size=size, offset=offset, next_offset=offset + len(chunk),
                        data=chunk.decode('latin-1')))


def _sharing_call(fn, *args):
    try:
        return jsonify(fn(*args))
    except KeyError:
        return jsonify({'error': 'That vehicle is not in the latest scan. Scan the network again.'}), 404
    except data_sharing.PeerError as e:
        return jsonify({'error': str(e)}), 502


@app.route('/peers/scan', methods=['POST'])
def peers_scan():
    started = sharing.start_scan()
    return jsonify(sharing.scan_status()), (202 if started else 409)


@app.route('/peers')
def peers():
    return jsonify(sharing.scan_status())


@app.route('/peers/tracking', methods=['GET', 'POST'])
def peers_tracking():
    """Show the other vehicles' positions on Cockpit's maps (on by default)."""
    if request.method == 'POST':
        sharing.set_tracking((request.get_json(silent=True) or {}).get('on', True))
    return jsonify({'tracking': sharing.tracking, 'tracks': sharing.tracks()})


@app.route('/peers/<peer_id>/log_files')
def peer_log_files(peer_id):
    return _sharing_call(sharing.log_files, peer_id)


@app.route('/peers/copy', methods=['POST'])
def peers_copy():
    body = request.get_json(silent=True) or {}
    files = body.get('files') or []
    if not isinstance(files, list):
        return jsonify({'error': 'files must be a list of log file names'}), 400
    return _sharing_call(lambda: {'queued': sharing.copy(str(body.get('peer')), files)})


@app.route('/peers/copy_status')
def peers_copy_status():
    return jsonify({'jobs': sharing.copy_status()})


@app.route('/sync/start', methods=['POST'])
def sync_start():
    body = request.get_json(silent=True) or {}
    return _sharing_call(lambda: {'started': sharing.start_sync(str(body.get('peer')))})


@app.route('/sync/stop', methods=['POST'])
def sync_stop():
    body = request.get_json(silent=True) or {}
    return jsonify({'stopped': sharing.stop_sync(str(body.get('peer')))})


@app.route('/sync/status')
def sync_status():
    return jsonify({'vehicles': sharing.sync_status()})


@app.route('/sync/points')
def sync_points():
    try:
        since = int(request.args.get('since', 0))
    except ValueError:
        since = 0
    return jsonify(sharing.sync_points(since))


@app.route('/log_points')
def log_points():
    """Soundings for the selected files as [lat, lon, measured depth m, confidence, unix ms, file index]
    rows, plus per-file metadata (start/end time, altitude availability) for tide entry."""
    if contour_processing is None:
        return _processing_unavailable()
    names = [n for n in request.args.get('files', '').split(',') if n]
    try:
        points, files = contour_processing.load_survey(_resolve_log_files(names))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    cp = contour_processing
    total = int(points.shape[0])
    stride = max(1, math.ceil(total / MAX_PREVIEW_POINTS))
    sample = points[::stride]
    rows = [[round(float(r[cp.LAT]), 7), round(float(r[cp.LON]), 7), round(float(r[cp.DEPTH]), 2),
             int(r[cp.CONF]), int(round(r[cp.TIME] * 1000)), int(r[cp.FILE])] for r in sample]
    bounds = None
    if total:
        bounds = [[float(points[:, cp.LAT].min()), float(points[:, cp.LON].min())],
                  [float(points[:, cp.LAT].max()), float(points[:, cp.LON].max())]]
    return jsonify({'points': rows, 'files': files, 'total': total, 'stride': stride, 'bounds': bounds})


def _online_tides(paths, settings, refresh=False):
    """Fetch (or load cached) online tide series for each log when online tides are selected.

    Returns {file name: series} or None. Raises ValueError with a user-facing message.
    """
    if settings.vertical_reference != 'tide' or settings.tide_source != 'online':
        return None
    points, files = contour_processing.load_survey(paths)
    series = {}
    for log in contour_processing.log_summaries(points, files):
        try:
            series[log['name']] = tide_service.series_for_log(
                log['name'], log['lat'], log['lon'], log['start'], log['end'],
                settings.prefer_measured, settings.max_station_km, refresh)
        except tides.TideError as e:
            raise ValueError(f"{log['name']}: {e}")
    return series


def _tide_summary(series, settings):
    """What went into the depth reduction, for the output record and UI."""
    if not series:
        return None
    out = {}
    for name, s in series.items():
        st = s.get('station') or {}
        out[name] = {
            'provider': s['provider'], 'station_id': st.get('id'), 'station_name': st.get('name'),
            'station_type': st.get('type'), 'distance_km': st.get('distance_km'), 'product': s['product'],
            'datum': settings.tide_datum.upper(), 'msl_above_datum_m': s['datums'].get(settings.tide_datum),
            'approximate': s.get('approximate', False), 'attribution': s.get('attribution'),
        }
    return out


def _processing_inputs(body):
    """Common request fields for /log_qc and /process_contours."""
    paths = _resolve_log_files(body.get('files') or [])
    settings = contour_processing.ContourSettings.from_dict(body.get('settings') or {})
    tides = body.get('tides') or {}
    if not isinstance(tides, dict):
        raise ValueError("tides must be an object keyed by file name")
    overlaps = body.get('exclude_overlaps') or []
    if not isinstance(overlaps, list) or not all(isinstance(r, dict) for r in overlaps):
        raise ValueError("exclude_overlaps must be a list of {file, other} objects")
    return paths, settings, body.get('polygon') or None, tides, body.get('exclude') or [], overlaps


@app.route('/log_qc', methods=['POST'])
def log_qc():
    """Data-quality report for the soundings that would be meshed with these inputs."""
    if contour_processing is None:
        return _processing_unavailable()
    try:
        paths, settings, polygon, manual_tides, exclude, overlaps = _processing_inputs(request.get_json(silent=True) or {})
        series = _online_tides(paths, settings)
        return jsonify(contour_processing.analyse(paths, polygon, settings, manual_tides, exclude, overlaps, series))
    except ValueError as e:  # includes ProcessingError
        return jsonify({'error': str(e)}), 400


def _output_basename(paths, settings):
    """Name outputs after the survey and the settings a user is likely to vary.

    e.g. ping_survey_2026-10-01_16-10-00_contours_0.5m-2m_conf95
    """
    stem = os.path.splitext(os.path.basename(paths[0]))[0]
    if len(paths) > 1:
        stem += f"_plus{len(paths) - 1}"
    stem = re.sub(r'[^A-Za-z0-9_.-]+', '_', stem)[:80]
    if settings.vertical_reference == 'gps':
        ref = '_gps'
    elif settings.tide_source == 'online':
        ref = '_' + settings.tide_datum      # depths below LAT / MLLW / MSL
    else:
        ref = ''
    return f"{stem}_contours_{settings.minor_m:g}m-{settings.major_m:g}m_conf{settings.min_conf:g}{ref}"


def _remove_other_outputs(keep_base, out_dir=PROCESSED_DIR):
    """Only the latest output is kept, so the files on disk always match what the UI shows."""
    for f in os.listdir(out_dir):
        if f.startswith(keep_base + '.') or f.startswith(keep_base + '_preview.'):
            continue
        try:
            os.remove(os.path.join(out_dir, f))
        except OSError as e:
            print(f"Could not remove old output {f}: {e}")


# The latest contour job: {id, state: running | done | error, stage, pct, started, result | error}.
# Processing takes tens of seconds on a Pi, so it runs in the background and the UI polls /process_status.
_job_lock = threading.Lock()
_job = None


def _update_job(**fields):
    with _job_lock:
        _job.update(fields)


@app.route('/process_contours', methods=['POST'])
def process_contours():
    """Start building a TIN mesh from the selected logs and writing a transparent contour GeoTIFF.

    Returns 202 with the job; poll /process_status for progress and the result. Only one job runs at a time.
    """
    global _job
    if contour_processing is None:
        return _processing_unavailable()
    body = request.get_json(silent=True) or {}
    try:
        inputs = _processing_inputs(body)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    with _job_lock:
        if _job and _job['state'] == 'running':
            return jsonify(dict(_job, error='Contours are already being generated')), 409
        started = time.time()
        _job = {'id': int(started * 1000), 'state': 'running', 'stage': 'Starting', 'pct': 0, 'started': started}
        job = dict(_job)
    threading.Thread(target=_run_contour_job, args=(body, inputs), daemon=True).start()
    return jsonify(job), 202


@app.route('/process_status')
def process_status():
    with _job_lock:
        return jsonify(dict(_job, now=time.time()) if _job else {'state': 'idle'})


def _run_contour_job(body, inputs):
    try:
        summary = _process_contours(body, *inputs)
    except ValueError as e:  # includes ProcessingError
        _update_job(state='error', error=str(e))
    except Exception as e:
        print(f"Contour processing failed: {e}")
        _update_job(state='error', error=f'Processing failed: {e}')
    else:
        _update_job(state='done', stage='Done', pct=100, result=summary)


def _process_contours(body, paths, settings, polygon, manual_tides, exclude, overlaps):
    # Interface Tour runs go to their own folder and aren't put on Cockpit's maps.
    tour = bool(body.get('tour'))
    out_dir = TOUR_DIR if tour else PROCESSED_DIR
    online = settings.vertical_reference == 'tide' and settings.tide_source == 'online'
    _update_job(stage='Fetching tide data' if online else 'Starting')
    series = _online_tides(paths, settings)
    # Dismissed spikes stay in the mesh when spikes are excluded.
    keep_spikes = [i[len('spike:'):].rsplit('|', 1) for i in body.get('ignored') or []
                   if isinstance(i, str) and i.startswith('spike:')]

    os.makedirs(out_dir, exist_ok=True)
    # Write under a temporary name: with auto-tune the intervals in the final name are only
    # known once processing has run.
    tmp = os.path.join(out_dir, f".processing_{os.getpid()}_{threading.get_ident()}")
    started = time.time()
    summary = contour_processing.process(paths, polygon, settings, tmp + '.tif', tmp + '.png',
                                         manual_tides, exclude, overlaps, series, tmp + '.geojson',
                                         keep_spikes=keep_spikes,
                                         progress=lambda stage, done: _update_job(stage=stage, pct=round(done * 100, 1)))
    effective = contour_processing.ContourSettings.from_dict(summary['settings'])
    base = _output_basename(paths, effective)
    tif = os.path.join(out_dir, base + '.tif')
    preview = os.path.join(out_dir, base + '_preview.png')
    os.replace(tmp + '.tif', tif)
    os.replace(tmp + '.png', preview)
    geojson = os.path.join(out_dir, base + '.geojson')
    os.replace(tmp + '.geojson', geojson)

    summary.update({
        'tif': os.path.basename(tif),
        'preview': os.path.basename(preview),
        'geojson': os.path.basename(geojson),
        'source_files': [os.path.basename(p) for p in paths],
        'polygon': polygon,
        'tides': manual_tides,
        'tide_sources': _tide_summary(series, settings),
        'exclude': exclude,
        'exclude_overlaps': overlaps,
        'ignored': body.get('ignored') or [],
        'created': time.time(),
        'elapsed_s': round(time.time() - started, 2),
        'size_mb': round(os.path.getsize(tif) / (1024 * 1024), 2),
        'url_base': 'processed_tour/' if tour else 'processed/',   # where the UI fetches the files
        'tour': tour,
    })
    with open(os.path.join(out_dir, base + '.json'), 'w') as f:
        json.dump(summary, f)
    _remove_other_outputs(base, out_dir)
    print(f"Generated {summary['tif']} in {summary['elapsed_s']}s{' (Interface Tour)' if tour else ''}")
    contours = None if tour else _contours_message(summary)
    if contours:
        cockpit.send(contours)
    return summary


@app.route('/tide_fetch', methods=['POST'])
def tide_fetch():
    """Online tide series for each selected log, shown in the UI before processing."""
    if contour_processing is None:
        return _processing_unavailable()
    body = request.get_json(silent=True) or {}
    try:
        paths = _resolve_log_files(body.get('files') or [])
        settings = contour_processing.ContourSettings.from_dict(body.get('settings') or {})
        points, files = contour_processing.load_survey(paths)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    datum = settings.tide_datum
    results = {}
    for log in contour_processing.log_summaries(points, files):
        try:
            s = tide_service.series_for_log(log['name'], log['lat'], log['lon'], log['start'], log['end'],
                                            settings.prefer_measured, settings.max_station_km,
                                            bool(body.get('refresh')))
        except tides.TideError as e:
            results[log['name']] = {'error': str(e)}
            continue
        offset = s['datums'].get(datum)
        times, heights = s['times'], s['heights']
        in_log = [(t, h) for t, h in zip(times, heights) if log['start'] - 60 <= t <= log['end'] + 60]
        step = max(1, len(in_log) // 60)
        spark = in_log[::step]
        level = lambda t: round(float(_interp(t, times, heights)) + (offset or 0), 3)
        results[log['name']] = {
            'provider': s['provider'], 'station': s.get('station'), 'product': s['product'],
            'approximate': s.get('approximate', False), 'warnings': s.get('warnings', []),
            'attribution': s.get('attribution'), 'cached': s.get('cached', False), 'fetched_at': s.get('fetched_at'),
            'datums': s['datums'], 'datum': datum, 'datum_available': offset is not None,
            'start': log['start'], 'end': log['end'],
            'start_m': level(log['start']) if offset is not None else None,
            'end_m': level(log['end']) if offset is not None else None,
            'min_m': round(min([h + offset for _, h in in_log] + [level(log['start']), level(log['end'])]), 3)
            if offset is not None else None,
            'max_m': round(max([h + offset for _, h in in_log] + [level(log['start']), level(log['end'])]), 3)
            if offset is not None else None,
            'series': [[t, round(h + (offset or 0), 3)] for t, h in spark],
        }
    return jsonify({'files': results})


def _interp(t, times, heights):
    import bisect
    i = bisect.bisect_left(times, t)
    if i <= 0:
        return heights[0]
    if i >= len(times):
        return heights[-1]
    t0, t1 = times[i - 1], times[i]
    return heights[i - 1] + (heights[i] - heights[i - 1]) * (t - t0) / (t1 - t0)


@app.route('/tide_config', methods=['GET', 'POST'])
def tide_config():
    """WorldTides API key (stored on the vehicle; only a masked form is ever returned)."""
    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
        tide_service.set_worldtides_key(str(body.get('worldtides_key') or ''))
    return jsonify(tide_service.public_config())


@app.route('/tide_config/test', methods=['POST'])
def tide_config_test():
    body = request.get_json(silent=True) or {}
    key = str(body.get('worldtides_key') or '') or tide_service.worldtides_key()
    if not key:
        return jsonify({'error': 'Enter a WorldTides API key first'}), 400
    try:
        return jsonify(tide_service.test_worldtides_key(key))
    except tides.TideError as e:
        return jsonify({'error': str(e)}), 400


@app.route('/processed_files')
def processed_files():
    """Return the most recently generated contour GeoTIFF (only one is kept)."""
    latest = _latest_output()
    return jsonify({'files': [latest] if latest else []})


def _latest_output():
    """Metadata of the most recently generated contour output, or None when there is none."""
    latest = None
    if os.path.isdir(PROCESSED_DIR):
        for f in os.listdir(PROCESSED_DIR):
            if not f.endswith('.json'):
                continue
            try:
                with open(os.path.join(PROCESSED_DIR, f)) as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                continue
            if not os.path.isfile(os.path.join(PROCESSED_DIR, meta.get('tif', ''))):
                continue
            if latest is None or meta.get('created', 0) > latest.get('created', 0):
                latest = meta
    return latest


# Cockpit overlay ids are shared by every extension, so ours carry the extension's name.
CONTOURS_OVERLAY_ID = 'pingsurvey-contours'


def _contours_message(meta):
    """The Cockpit command that shows an output's contour lines, or None when it has no GeoJSON."""
    geojson_name = (meta or {}).get('geojson')
    if not geojson_name:
        return None
    try:
        with open(os.path.join(PROCESSED_DIR, geojson_name)) as f:
            geojson = json.load(f)
    except (OSError, ValueError) as e:
        print(f"Could not read {geojson_name} for Cockpit: {e}")
        return None
    return {'type': 'cockpit:setMapOverlay',
            'overlay': {'id': CONTOURS_OVERLAY_ID, 'name': 'Survey contours', 'geojson': geojson}}


LIVE_OVERLAY_ID = 'pingsurvey-live'
# The same default as post-mission processing, so the live view shows the soundings the contours would use.
LIVE_MIN_CONFIDENCE = contour_processing.ContourSettings().min_conf if contour_processing else 95.0
# Each sounding is drawn as the sonar's footprint on the seabed, like the post-mission map does.
_LIVE_HALF_BEAM_TAN = math.tan(math.radians((contour_processing.BEAM_WIDTH_DEG if contour_processing else 25.0) / 2))
# How far past the deepest/shallowest sounding so far the colour scale reaches, so it is widened (and every
# sounding re-sent) only now and then rather than on every new extreme.
_LIVE_RANGE_MARGIN_M = 1.0
# Viridis reversed: shallow is yellow, deep is purple.
_DEPTH_COLORS = ['#fde725', '#b5de2b', '#6ece58', '#35b779', '#1f9e89', '#26828e', '#31688e', '#3e4989',
                 '#482878', '#440154']

_live_lock = threading.Lock()
_live_soundings = []        # (lat, lon, depth_m) of this session's accepted soundings
_live_depth_range = None    # (shallowest, deepest) the colours are spread over; None until the first sounding


def _sounding_feature(lat, lon, depth, depth_range):
    lo, hi = depth_range
    index = round((depth - lo) / (hi - lo) * (len(_DEPTH_COLORS) - 1))
    color = _DEPTH_COLORS[min(max(index, 0), len(_DEPTH_COLORS) - 1)]
    return {
        'type': 'Feature',
        # Outline in the depth colour with only a faint fill, so overlap between passes stays readable.
        'properties': {'depth_m': round(depth, 2), 'radius': round(depth * _LIVE_HALF_BEAM_TAN, 2),
                       'stroke': color, 'stroke-width': 1.5, 'stroke-opacity': 0.9,
                       'fill': color, 'fill-opacity': 0.12},
        'geometry': {'type': 'Point', 'coordinates': [lon, lat]},
    }


def _live_overlay_message():
    """The Cockpit command that draws every live sounding so far. Call with _live_lock held."""
    features = [_sounding_feature(lat, lon, depth, _live_depth_range) for lat, lon, depth in _live_soundings]
    return {'type': 'cockpit:setMapOverlay',
            'overlay': {'id': LIVE_OVERLAY_ID, 'name': 'Live soundings', 'live': True,
                        'geojson': {'type': 'FeatureCollection', 'features': features}}}


def _live_start():
    """Start a new live survey on Cockpit's maps, dropping the previous one's soundings."""
    global _live_depth_range
    with _live_lock:
        _live_soundings.clear()
        _live_depth_range = None
        message = _live_overlay_message()
    cockpit.send(message)


def _live_sounding(row):
    """Draw a logged (or simulated) row on Cockpit's maps, when it is a sounding post-processing would use."""
    global _live_depth_range
    try:
        depth = float(row[3]) / 100
        confidence = float(row[4])
        lat, lon = float(row[8]), float(row[9])
    except (IndexError, ValueError):
        return
    if depth <= 0 or confidence < LIVE_MIN_CONFIDENCE or (lat == 0 and lon == 0):
        return
    with _live_lock:
        _live_soundings.append((lat, lon, depth))
        if _live_depth_range and _live_depth_range[0] <= depth <= _live_depth_range[1]:
            message = {'type': 'cockpit:appendMapOverlayFeatures', 'id': LIVE_OVERLAY_ID,
                       'features': [_sounding_feature(lat, lon, depth, _live_depth_range)]}
        else:
            # Re-sending everything keeps one colour per depth for the whole survey. The first sounding of a
            # session always lands here, which also creates the overlay on a Cockpit that has none yet.
            lo, hi = _live_depth_range or (depth, depth)
            _live_depth_range = (min(lo, depth - _LIVE_RANGE_MARGIN_M), max(hi, depth + _LIVE_RANGE_MARGIN_M))
            message = _live_overlay_message()
    cockpit.send(message)


BOAT_OVERLAY_PREFIX = 'pingsurvey-boat-'
LOST_BOAT_COLOR = '#9e9e9e'


def _boat_overlay_message(track):
    """The Cockpit command that shows another vehicle's position and recent track.

    Cockpit's overlays have no text labels, so each vehicle is its own overlay named after it (listed in the
    map's layer control) and drawn in the same colour as in the Data Sharing tab: a trail of its last couple
    of minutes and a large dot where it is now. A vehicle that stopped answering turns grey.
    """
    color = LOST_BOAT_COLOR if track['lost'] else track['color']
    features = []
    if len(track['trail']) >= 2:
        features.append({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': track['trail']},
                         'properties': {'stroke': color, 'stroke-width': 3, 'stroke-opacity': 0.7}})
    pos = track['position']
    features.append({'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [round(pos['lon'], 7), round(pos['lat'], 7)]},
                     'properties': {'marker-color': color, 'marker-size': 'large'}})
    name = track['name'] + (' (lost contact)' if track['lost'] else ' (other boat)')
    return {'type': 'cockpit:setMapOverlay',
            'overlay': {'id': BOAT_OVERLAY_PREFIX + track['id'][:12], 'name': name, 'live': True,
                        'geojson': {'type': 'FeatureCollection', 'features': features}}}


def _send_boat_overlays(tracks, removed_ids):
    """Called by the Data Sharing tracker after each round of position updates."""
    for track in tracks:
        cockpit.send(_boat_overlay_message(track))
    for pid in removed_ids:
        cockpit.send({'type': 'cockpit:removeMapOverlay', 'id': BOAT_OVERLAY_PREFIX + pid[:12]})


def _cockpit_snapshot():
    """Messages that bring a newly connected Cockpit up to date."""
    messages = [_boat_overlay_message(t) for t in sharing.tracks()]
    contours = _contours_message(_latest_output())
    if contours:
        messages.append(contours)
    with _live_lock:
        if _live_soundings:
            messages.append(_live_overlay_message())
    return messages


cockpit = cockpit_link.CockpitLink(app, '/cockpit_ws', _cockpit_snapshot)

os.makedirs(LOGS_DIR, exist_ok=True)
INSTANCE_ID = data_sharing.instance_id(LOGS_DIR)
sharing = data_sharing.DataSharing(LOGS_DIR, _local_peer_info, on_tracks=_send_boat_overlays)


@app.route('/processed/<path:filename>')
def download_processed(filename):
    """Serve a generated GeoTIFF (as a download) or its PNG preview."""
    path = _safe_path(PROCESSED_DIR, filename, ('.tif', '.png'))
    if path is None:
        return jsonify({'error': 'File not found'}), 404
    return send_file(path, as_attachment=path.endswith('.tif'), max_age=0)


@app.route('/processed_tour/<path:filename>')
def download_tour_output(filename):
    """The Interface Tour's GeoTIFF or preview."""
    path = _safe_path(TOUR_DIR, filename, ('.tif', '.png'))
    if path is None:
        return jsonify({'error': 'File not found'}), 404
    return send_file(path, as_attachment=path.endswith('.tif'), max_age=0)


# ---------------------------------------------------------------------------
# Interface Tour
# ---------------------------------------------------------------------------

EXAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'examples')
TOUR_EXAMPLES = ('example_small_survey.csv', 'example_large_survey.csv')


@app.route('/tour/setup', methods=['POST'])
def tour_setup():
    """Put the example surveys in the log folder (kept afterwards so students can keep practising)."""
    ensure_logs_dir()
    examples, warnings = {}, []
    for name in TOUR_EXAMPLES:
        src = os.path.join(EXAMPLES_DIR, name)
        dst = os.path.join(LOGS_DIR, name)
        if not os.path.isfile(src):
            return jsonify({'error': f'The example {name} is missing from this image'}), 500
        if not os.path.exists(dst):
            shutil.copyfile(src, dst)
        elif os.path.getsize(dst) != os.path.getsize(src):
            # Never overwrite: a file with this name that isn't our example belongs to the user.
            warnings.append(f'{name} in the log folder is not the original example; the tour uses it as it is.')
        with open(dst, newline='') as f:
            rows = sum(1 for _ in f) - 1
        examples['small' if 'small' in name else 'large'] = {'name': name, 'rows': rows}
    return jsonify({'examples': examples, 'warnings': warnings})


if __name__ == '__main__':
    # Ensure logs directory exists at startup
    ensure_logs_dir()
    ensure_offline_maps_dir()
    
    print("Starting Ping Survey Extension...")
    print(f"Logs directory: {LOGS_DIR}")
    print(f"Offline maps directory: {OFFLINE_MAPS_DIR}")
    print(f"Cache size limit: {TILE_CACHE_SIZE_LIMIT / (1024**3):.1f} GB")
    
    app.run(host='0.0.0.0', port=5420)