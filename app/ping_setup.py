"""Ping setup: where depth readings come from, what is wrong when none arrive, and how to fix it.

A Ping reaches this extension as MAVLink DISTANCE_SENSOR messages, in one of two ways:

- "blueos": the Ping is wired to the vehicle computer (a Navigator UART or USB) and the BlueOS Ping
  service reads it. With its MAVLink output switched on, the service sends DISTANCE_SENSOR as
  component 194 about five times a second, with the Ping's confidence as signal_quality. The output
  is OFF for a newly found Ping, which is the most common reason for a new setup to log no depth.
  ArduPilot also uses (and re-sends) the readings when RNGFND1_TYPE = 10 (MAVLink), as the BlueBoat
  image sets it.
- "ardupilot": the Ping is wired to a serial port the autopilot reads (RNGFND1_TYPE = 23, the port's
  SERIALn_PROTOCOL = 9 at SERIALn_BAUD = 115). ArduPilot sends DISTANCE_SENSOR from the autopilot
  (component 1), at only 1 Hz by default on Rover, so this module asks it for 5 Hz.

diagnose() works out which setup a vehicle has and lists what is wrong. Fixes that are harmless and
reversible (switching on the Ping service's MAVLink output, asking for a faster rate) are applied
automatically; fixes that change autopilot parameters need the user to confirm, the vehicle to be
disarmed, and an autopilot restart (apply_fix()).
"""

import json
import threading
import time
from datetime import datetime, timezone

import requests

import sonar_watchdog

BLUEOS = sonar_watchdog.BLUEOS
M2R = f'{BLUEOS}/mavlink2rest/mavlink'
M2R_WS = BLUEOS.replace('http://', 'ws://').replace('https://', 'wss://') + '/mavlink2rest/ws/mavlink?filter=PARAM_VALUE'
PING_SENSORS_URL = f'{BLUEOS}/ping/v1.0/sensors'
AUTOPILOT_URL = f'{BLUEOS}/ardupilot-manager/v1.0'

FRESH_S = sonar_watchdog.STALE_AFTER_S     # older readings are not live
DOWN = 'MAV_SENSOR_ROTATION_PITCH_270'
RNGFND_MAVLINK = 10
RNGFND_PING = 23
SERIAL_RANGEFINDER = 9
PING_BAUD = 115                            # SERIALn_BAUD is in thousands: 115 = 115200
ORIENT_DOWN = 25
WANTED_HZ = 5
SLOW_HZ = 3                                # below this, ask the autopilot for WANTED_HZ
MSG_DISTANCE_SENSOR = 132
ARMED_FLAG = 128                           # MAV_MODE_FLAG_SAFETY_ARMED
SERIAL_PORTS = range(0, 8)                 # SERIAL0..SERIAL7 (missing ones are skipped)
# BlueOS's ArduPilot serial letters (ArduPilot's Linux -A..-J options) and the SERIALn each one is.
SERIAL_LETTERS = {'A': 0, 'C': 1, 'D': 2, 'B': 3, 'E': 4, 'F': 5, 'G': 6, 'H': 7, 'I': 8, 'J': 9}
# How this extension identifies itself when it sends MAVLink (a ground-station id, like BlueOS's own tools).
SENDER = {'system_id': 255, 'component_id': 190, 'sequence': 0}


class SetupError(Exception):
    """A user-facing problem talking to BlueOS or the autopilot."""


# --- MAVLink through mavlink2rest ---------------------------------------------------------

def _age_s(entry):
    try:
        last = datetime.fromisoformat(entry['status']['time']['last_update'].replace('Z', '+00:00'))
    except (KeyError, TypeError, ValueError):
        return None
    return max(0.0, (datetime.now(timezone.utc) - last).total_seconds())


def vehicles_tree():
    """{system id: {component id: {message name: mavlink2rest entry}}} for everything mavlink2rest has seen.

    Recent mavlink2rest answers /vehicles with the whole tree; older versions list the ids only, so walk
    their components instead.
    """
    data = requests.get(f'{M2R}/vehicles', timeout=5).json()
    tree = {}
    if isinstance(data, dict):
        for sid, vehicle in data.items():
            comps = (vehicle or {}).get('components') or {}
            tree[int(sid)] = {int(cid): (c or {}).get('messages') or {} for cid, c in comps.items()}
        return tree
    for sid in data:
        comps = requests.get(f'{M2R}/vehicles/{sid}/components', timeout=5).json()
        tree[int(sid)] = {}
        for cid in comps if isinstance(comps, list) else comps.keys():
            tree[int(sid)][int(cid)] = requests.get(f'{M2R}/vehicles/{sid}/components/{cid}/messages', timeout=5).json()
    return tree


def autopilot(tree):
    """(system id, armed) of the ArduPilot autopilot (component 1 sending an ArduPilot heartbeat), or (None, None)."""
    for sid, comps in sorted(tree.items()):
        hb = ((comps.get(1) or {}).get('HEARTBEAT') or {}).get('message') or {}
        if hb.get('autopilot', {}).get('type') == 'MAV_AUTOPILOT_ARDUPILOTMEGA':
            bits = (hb.get('base_mode') or {}).get('bits') or 0
            return sid, bool(bits & ARMED_FLAG)
    return None, None


def depth_sources(tree):
    """Every DISTANCE_SENSOR mavlink2rest has, newest information first."""
    ap_sid, _ = autopilot(tree)
    out = []
    for sid, comps in tree.items():
        for cid, msgs in comps.items():
            entry = msgs.get('DISTANCE_SENSOR')
            if not entry:
                continue
            m = entry.get('message') or {}
            age = _age_s(entry)
            out.append({
                'system': sid, 'component': cid,
                'kind': 'ardupilot' if (sid == ap_sid and cid == 1) else 'blueos_ping',
                'sensor_id': m.get('id'),
                'down': (m.get('orientation') or {}).get('type') == DOWN,
                'hz': round(float((entry.get('status') or {}).get('time', {}).get('frequency') or 0), 2),
                'age_s': None if age is None else round(age, 1),
                'depth_m': round((m.get('current_distance') or 0) / 100, 2),
                'max_m': round((m.get('max_distance') or 0) / 100, 1),
                'signal_quality': m.get('signal_quality'),
            })
    return sorted(out, key=lambda s: (s['age_s'] is None, s['age_s'] or 0))


def choose_source(sources):
    """The depth source to log: live and pointing down; the BlueOS Ping service first (faster, and its
    confidence comes straight from the Ping), then the autopilot; the faster one when there are several."""
    live = [s for s in sources if s['down'] and s['age_s'] is not None and s['age_s'] <= FRESH_S]
    live.sort(key=lambda s: (s['kind'] != 'blueos_ping', -s['hz']))
    return live[0] if live else None


def _send(message):
    r = requests.post(M2R, data=json.dumps({'header': SENDER, 'message': message}), timeout=3)
    if r.status_code != 200:
        raise SetupError(f'mavlink2rest refused {message.get("type")}: {r.text[:200]}')


def _param_id(name):
    return list(name) + ['\0'] * (16 - len(name))


def _param_exchange(sysid, requests_to_send, wanted, timeout=4.0):
    """Send PARAM messages and collect the PARAM_VALUE answers for the names in `wanted`.

    Listens on mavlink2rest's websocket (as BlueOS's own tools do): its REST endpoint keeps only the
    latest PARAM_VALUE, which another client loading parameters can overwrite before it is read.
    Returns {name: (value, mavlink type)} for the names answered.
    """
    import simple_websocket
    got = {}
    ws = simple_websocket.Client.connect(M2R_WS)
    try:
        for message in requests_to_send:
            _send(message)
        end = time.time() + timeout
        while time.time() < end and not set(wanted) <= set(got):
            raw = ws.receive(timeout=0.3)
            if not raw:
                continue
            data = json.loads(raw)
            header, m = data.get('header') or {}, data.get('message') or {}
            if header.get('system_id') != sysid or m.get('type') != 'PARAM_VALUE':
                continue
            name = ''.join(m.get('param_id') or []).rstrip('\0')
            if name in wanted:
                got[name] = (m.get('param_value'), (m.get('param_type') or {}).get('type'))
    finally:
        ws.close()
    return got


def read_params(sysid, names):
    """{name: (value, type)} for the autopilot parameters that exist; one retry for any unanswered."""
    names = list(names)
    got = {}
    for _ in range(2):
        missing = [n for n in names if n not in got]
        if not missing:
            break
        got.update(_param_exchange(sysid, [{
            'type': 'PARAM_REQUEST_READ', 'target_system': sysid, 'target_component': 1,
            'param_id': _param_id(n), 'param_index': -1} for n in missing], missing))
    return got


def set_params(sysid, changes, types):
    """Set {name: value} and check each read back; raises SetupError naming any that did not take."""
    msgs = [{'type': 'PARAM_SET', 'target_system': sysid, 'target_component': 1, 'param_id': _param_id(n),
             'param_value': float(v), 'param_type': {'type': types.get(n) or 'MAV_PARAM_TYPE_INT8'}}
            for n, v in changes.items()]
    got = _param_exchange(sysid, msgs, list(changes))
    missing = [n for n in changes if n not in got]
    if missing:                          # read back whatever the echo missed
        got.update(read_params(sysid, missing))
    wrong = [n for n, v in changes.items() if n not in got or abs(float(got[n][0]) - float(v)) > 1e-3]
    if wrong:
        raise SetupError(f'The autopilot did not accept {", ".join(wrong)}')


def request_depth_rate(sysid, hz=WANTED_HZ):
    """Ask the autopilot to send DISTANCE_SENSOR `hz` times a second (until it restarts)."""
    _send({'type': 'COMMAND_LONG', 'command': {'type': 'MAV_CMD_SET_MESSAGE_INTERVAL'},
           'param1': float(MSG_DISTANCE_SENSOR), 'param2': float(int(1e6 / hz)), 'param3': 0.0, 'param4': 0.0,
           'param5': 0.0, 'param6': 0.0, 'param7': 0.0,
           'target_system': sysid, 'target_component': 1, 'confirmation': 0})


# --- BlueOS services ----------------------------------------------------------------------

def ping_service_sensors():
    """(Ping1D sensors as {port, mavlink}, error) from the BlueOS Ping service."""
    sensors, error = sonar_watchdog.ping_service_sensors()
    if sensors is None:
        return None, error
    return [{'port': s.get('port') or str(s.get('ethernet_discovery_info') or ''),
             'mavlink': bool((s.get('driver_status') or {}).get('mavlink_driver_enabled'))}
            for s in sensors if s.get('ping_type') == 'Ping1D'], None


def enable_ping_mavlink(port):
    r = requests.post(PING_SENSORS_URL, json={'port': port, 'mavlink_driver': True}, timeout=5)
    if r.status_code != 200:
        raise SetupError(f'BlueOS did not switch on the Ping output ({r.status_code})')


def autopilot_serial_list():
    """The ports BlueOS hands to ArduPilot, as BlueOS lists them ([{port: letter, endpoint: device}]).

    Only on Navigator and other Linux boards, where ArduPilot runs on the vehicle computer; empty for a
    separate flight controller such as a Pixhawk.
    """
    try:
        serials = requests.get(f'{AUTOPILOT_URL}/serials', timeout=5).json()
    except (requests.RequestException, ValueError):
        return []
    return serials if isinstance(serials, list) else []


def autopilot_serials():
    """{SERIALn: device} for the ports BlueOS hands to ArduPilot."""
    return {SERIAL_LETTERS[s['port']]: s.get('endpoint') for s in autopilot_serial_list() if s.get('port') in SERIAL_LETTERS}


def set_autopilot_serials(serials):
    """Replace the ports BlueOS hands to ArduPilot (takes effect when the autopilot restarts)."""
    r = requests.put(f'{AUTOPILOT_URL}/serials', json=serials, timeout=10)
    if r.status_code != 200:
        raise SetupError(f"BlueOS did not change the autopilot's serial ports ({r.status_code})")


def ping_ignored_ports():
    return requests.get(f'{BLUEOS}/ping/v1.0/ignored_ports', timeout=5).json()


def set_ping_ignored_ports(ports):
    r = requests.post(f'{BLUEOS}/ping/v1.0/ignored_ports', json=sorted(ports), timeout=5)
    if r.status_code != 200:
        raise SetupError(f"BlueOS did not change the Ping service's ignored ports ({r.status_code})")


def autopilot_board():
    try:
        b = requests.get(f'{AUTOPILOT_URL}/board', timeout=5).json()
        fw = requests.get(f'{AUTOPILOT_URL}/firmware_info', timeout=5).json()
        return {'board': b.get('name'), 'firmware': f"{fw.get('version')} {fw.get('type', '')}".strip()}
    except (requests.RequestException, ValueError, AttributeError):
        return {'board': None, 'firmware': None}


def restart_autopilot():
    r = requests.post(f'{AUTOPILOT_URL}/restart', timeout=30)
    if r.status_code != 200:
        raise SetupError(f'BlueOS did not restart the autopilot ({r.status_code})')


# --- Diagnosis ----------------------------------------------------------------------------

def _problem(code, level, title, detail, fix=None):
    return {'code': code, 'level': level, 'title': title, 'detail': detail, 'fix': fix}


def _fix(fix_id, label, changes, explanation):
    return {'id': fix_id, 'label': label, 'kind': 'confirm', 'restart': True, 'explanation': explanation,
            'changes': [{'param': p, 'to': v} for p, v in changes.items()], 'blocked': None}


def diagnose(apply_auto=True):
    """Which setup this vehicle has, where depth comes from, what is wrong, and the fixes for it.

    With apply_auto, the harmless fixes are applied straight away and listed under 'fixed'.
    """
    out = {'checked_at': time.time(), 'setup': 'none', 'source': None, 'sources': [], 'fixed': [],
           'problems': [], 'ping_service': {}, 'autopilot': {}, 'ardupilot_uses_depth': None}
    try:
        tree = vehicles_tree()
    except (requests.RequestException, ValueError) as e:
        out['problems'].append(_problem('no_mavlink', 'error', "Can't reach the vehicle's MAVLink",
                                        f'mavlink2rest did not answer ({type(e).__name__}). Check BlueOS is running.'))
        return out
    sources = depth_sources(tree)
    out['sources'] = sources
    out['source'] = choose_source(sources)

    sensors, service_error = ping_service_sensors()
    out['ping_service'] = {'sensors': sensors, 'error': service_error}

    sysid, armed = autopilot(tree)
    params, serial_map = {}, {}
    if sysid is not None:
        serial_map = autopilot_serials()
        names = ['RNGFND1_TYPE', 'RNGFND1_ORIENT'] + [f'SERIAL{n}_{k}' for n in SERIAL_PORTS for k in ('PROTOCOL', 'BAUD')]
        try:
            params = read_params(sysid, names)
        except Exception as e:      # websocket unavailable: diagnose from the messages alone
            out['problems'].append(_problem('params_unreadable', 'info', "Couldn't read the autopilot's settings",
                                            f'Reading parameters failed ({type(e).__name__}); some checks were skipped.'))
    value = lambda n: None if n not in params or params[n][0] is None else int(round(params[n][0]))
    rng_type, rng_orient = value('RNGFND1_TYPE'), value('RNGFND1_ORIENT')
    rangefinder_ports = [n for n in SERIAL_PORTS if value(f'SERIAL{n}_PROTOCOL') == SERIAL_RANGEFINDER]
    out['autopilot'] = dict(autopilot_board() if sysid is not None else {}, system=sysid, armed=armed,
                            rngfnd1_type=rng_type, rngfnd1_orient=rng_orient,
                            rangefinder_ports=[{'serial': n, 'device': serial_map.get(n), 'baud': value(f'SERIAL{n}_BAUD')}
                                               for n in rangefinder_ports])
    out['ardupilot_uses_depth'] = None if rng_type is None else rng_type in (RNGFND_MAVLINK, RNGFND_PING)

    blueos_ping = bool(sensors)
    ardupilot_ping = rng_type == RNGFND_PING
    out['setup'] = 'both' if blueos_ping and ardupilot_ping else 'blueos' if blueos_ping else 'ardupilot' if ardupilot_ping else 'none'
    blocked = 'The autopilot is not connected.' if sysid is None else 'Disarm the vehicle first.' if armed else None
    problems = out['problems']

    # Setup "blueos": the Ping service's MAVLink output must be on (it is off for a newly found Ping).
    for s in sensors or []:
        if not s['mavlink']:
            if apply_auto:
                try:
                    enable_ping_mavlink(s['port'])
                    s['mavlink'] = True
                    out['fixed'].append(f"Switched on the BlueOS Ping service's MAVLink output for the Ping on {s['port']}, "
                                        'so its depth readings reach this extension.')
                    continue
                except (requests.RequestException, SetupError) as e:
                    detail = f'Switching it on failed: {e}'
            else:
                detail = 'It will be switched on automatically.'
            problems.append(_problem('ping_mavlink_off', 'error', 'The Ping is not sending depth over MAVLink',
                                     f"BlueOS detects the Ping on {s['port']}, but its MAVLink output is off. {detail}"))

    if blueos_ping and not ardupilot_ping and sysid is not None and rng_type is not None and rng_type != RNGFND_MAVLINK:
        if rng_type == 0:
            problems.append(_problem(
                'autopilot_not_using_depth', 'info', "The autopilot isn't using the Ping",
                'This extension receives the depth, but ArduPilot ignores it, so it is not in the autopilot\'s own '
                'logs and features that use depth can\'t. Setting RNGFND1_TYPE to MAVLink makes ArduPilot use it.',
                dict(_fix('use_blueos_ping', 'Let the autopilot use the Ping',
                          {'RNGFND1_TYPE': RNGFND_MAVLINK, 'RNGFND1_ORIENT': ORIENT_DOWN},
                          'Sets RNGFND1_TYPE = 10 (MAVLink) and RNGFND1_ORIENT = 25 (down), then restarts the autopilot.'),
                     blocked=blocked)))
        else:
            problems.append(_problem(
                'rangefinder_in_use', 'info', 'The autopilot uses another rangefinder',
                f'RNGFND1_TYPE is {rng_type}, so ArduPilot reads a different rangefinder and not the Ping. This '
                'extension still receives the Ping\'s depth; nothing needs changing for surveys.'))

    if out['setup'] == 'both':
        problems.append(_problem(
            'both_setups', 'warning', 'The Ping is set up twice',
            'BlueOS reads the Ping, but ArduPilot is also set to read a Ping on its own serial port '
            f'(RNGFND1_TYPE = 23), where there isn\'t one. Using the BlueOS Ping service is the BlueBoat standard.',
            dict(_fix('use_blueos_ping', 'Use the BlueOS Ping service',
                      {'RNGFND1_TYPE': RNGFND_MAVLINK, 'RNGFND1_ORIENT': ORIENT_DOWN},
                      'Sets RNGFND1_TYPE = 10 (MAVLink) and RNGFND1_ORIENT = 25 (down), then restarts the autopilot.'),
                 blocked=blocked)))

    if ardupilot_ping:
        port_fixes = {f'SERIAL{n}_BAUD': PING_BAUD for n in rangefinder_ports if value(f'SERIAL{n}_BAUD') != PING_BAUD}
        if rng_orient is not None and rng_orient != ORIENT_DOWN:
            port_fixes['RNGFND1_ORIENT'] = ORIENT_DOWN
        if not rangefinder_ports and not blueos_ping:
            assigned = ', '.join(f'SERIAL{n} ({d})' for n, d in sorted(serial_map.items())) or 'none listed'
            problems.append(_problem(
                'no_rangefinder_port', 'error', 'No autopilot serial port is set for the Ping',
                'ArduPilot is set to read a Ping (RNGFND1_TYPE = 23), but no SERIALn_PROTOCOL is 9 (Rangefinder). '
                f'Set the port the Ping is wired to: SERIALn_PROTOCOL = 9 and SERIALn_BAUD = 115. Ports BlueOS gives '
                f'the autopilot: {assigned}. Or wire the Ping to the vehicle computer and let BlueOS read it.'))
        elif port_fixes:
            names = ', '.join(f'{k} = {v}' for k, v in port_fixes.items())
            problems.append(_problem(
                'ardupilot_ping_settings', 'error', "The autopilot's Ping settings are incomplete",
                f'The Ping needs a 115200 baud serial port and a downward rangefinder. Wrong now: {names} expected.',
                dict(_fix('fix_ardupilot_ping', 'Fix the Ping settings', port_fixes,
                          f'Sets {names}, then restarts the autopilot.'), blocked=blocked)))

    if ardupilot_ping and not blueos_ping:
        on_computer = [n for n in rangefinder_ports if serial_map.get(n)]
        if len(on_computer) == 1:
            n = on_computer[0]
            device = serial_map[n]
            move = _fix('move_to_blueos', 'Move the Ping to the BlueOS Ping service',
                        {'RNGFND1_TYPE': RNGFND_MAVLINK, 'RNGFND1_ORIENT': ORIENT_DOWN, f'SERIAL{n}_PROTOCOL': -1},
                        f'Takes {device} (SERIAL{n}) away from the autopilot so the BlueOS Ping service can read the Ping, '
                        'and sets the autopilot to use the Ping service\'s readings instead. The autopilot and the Ping '
                        'service restart; if BlueOS can\'t find the Ping within a minute, everything is put back as it was.')
            move.update(blocked=blocked, serial=n, device=device)
            ap = next((x for x in out['sources'] if x['kind'] == 'ardupilot'), None)
            rate = f"now {ap['hz']} times a second, and once a second again whenever the autopilot restarts" if ap else 'once a second by default'
            problems.append(_problem(
                'move_to_blueos', 'info', 'The Ping could send depth faster through BlueOS',
                f'The autopilot reads the Ping on SERIAL{n} ({device}) and passes its depth on ({rate}). The BlueOS Ping '
                'service reads it directly, about five times a second with the Ping\'s own confidence, and is how a '
                'BlueBoat is normally set up.', move))
        elif rangefinder_ports and not serial_map:
            problems.append(_problem(
                'rewire_for_blueos', 'info', 'The Ping is wired to the flight controller',
                "The autopilot's serial ports belong to a separate flight controller, which the vehicle computer can't "
                'read. To use the BlueOS Ping service (about five readings a second), wire the Ping to the vehicle '
                'computer instead, by USB with a BLUART adapter or to a free serial port, then check again.'))

    source = out['source']
    if source and source['kind'] == 'ardupilot' and source['hz'] < SLOW_HZ:
        if apply_auto and sysid is not None:
            try:
                request_depth_rate(sysid)
                out['fixed'].append(f"Asked the autopilot to send depth {WANTED_HZ} times a second (it was {source['hz']}), "
                                    'so every logged row has a new reading.')
            except (requests.RequestException, SetupError) as e:
                problems.append(_problem('slow_depth', 'warning', 'Depth arrives slowly',
                                         f"The autopilot sends depth {source['hz']} times a second; asking for more failed: {e}"))
        else:
            problems.append(_problem('slow_depth', 'warning', 'Depth arrives slowly',
                                     f"The autopilot sends depth only {source['hz']} times a second."))

    if not source and not any(p['level'] == 'error' for p in problems):
        if service_error and not ardupilot_ping:
            problems.append(_problem('ping_service_unreachable', 'error', "Can't reach the BlueOS Ping service", service_error))
        elif out['setup'] == 'none':
            problems.append(_problem(
                'no_ping', 'error', 'No Ping found',
                'BlueOS has not detected a Ping and the autopilot is not set to read one. Check the Ping has power '
                'and its cable is seated, then press Re-detect Ping (BlueOS only looks for a Ping when it starts).'))
        elif out['setup'] == 'ardupilot':
            ports = ', '.join(f"SERIAL{p['serial']}" + (f" ({p['device']})" if p['device'] else '') for p in out['autopilot']['rangefinder_ports'])
            problems.append(_problem(
                'ardupilot_no_readings', 'error', 'The autopilot gets no readings from the Ping',
                f'ArduPilot is set to read the Ping on {ports or "a serial port"}, but no depth arrives. Check the '
                "Ping's power and that its TX and RX wires go to the right port."))
        else:
            problems.append(_problem(
                'no_readings', 'error', 'No depth readings',
                'BlueOS lists the Ping and its MAVLink output is on, but no readings arrive. Check the Ping is in '
                'the water (it reads nothing in air) and its cable is seated.'))
    return out


def _wait_for_autopilot(sysid, timeout=90):
    """Wait until the autopilot's heartbeat is fresh again after a restart."""
    end = time.time() + timeout
    time.sleep(5)
    while time.time() < end:
        try:
            hb = requests.get(f'{M2R}/vehicles/{sysid}/components/1/messages/HEARTBEAT', timeout=3).json()
            if (_age_s(hb) or 99) < 3:
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(2)
    raise SetupError("The autopilot didn't come back after restarting")


class PingSetup:
    """Runs diagnoses in the background, keeps the latest, and applies confirmed fixes one at a time."""

    def __init__(self, on_change=None):
        self._lock = threading.Lock()
        self._latest = None
        self._running = False
        self._fix = {'state': 'idle', 'message': '', 'id': None, 'at': None}
        self._on_change = on_change              # called after auto fixes or a confirmed fix changed things

    def status(self):
        with self._lock:
            return {'diagnosis': self._latest, 'checking': self._running, 'fix': dict(self._fix)}

    def check(self, apply_auto=True, wait=False):
        """Start a diagnosis (unless one is running); with wait, return its result."""
        with self._lock:
            if self._running:
                start = False
            else:
                self._running = start = True
        if start:
            t = threading.Thread(target=self._run_check, args=(apply_auto,), daemon=True)
            t.start()
            if wait:
                t.join(30)
        elif wait:
            end = time.time() + 30
            while self._running and time.time() < end:
                time.sleep(0.2)
        return self.status()['diagnosis']

    def _run_check(self, apply_auto):
        try:
            result = diagnose(apply_auto)
            if result.get('fixed'):
                # The sources were read before the fixes: look again once readings have had time to arrive,
                # so the result shows the vehicle as it is now, and still says what was fixed.
                time.sleep(3)
                fixed = result['fixed']
                result = diagnose(apply_auto=False)
                result['fixed'] = fixed
        except Exception as e:
            result = {'checked_at': time.time(), 'setup': 'none', 'source': None, 'sources': [], 'fixed': [],
                      'problems': [_problem('check_failed', 'error', 'The Ping check failed', str(e))]}
        with self._lock:
            self._latest = result
            self._running = False
        if result.get('fixed') and self._on_change:
            self._on_change()

    def apply_fix(self, fix_id):
        """Apply a confirmed fix in the background. Returns False if one is already running."""
        with self._lock:
            if self._fix['state'] == 'running':
                return False
            self._fix = {'state': 'running', 'message': 'Checking the vehicle…', 'id': fix_id, 'at': time.time()}
        threading.Thread(target=self._run_fix, args=(fix_id,), daemon=True).start()
        return True

    def _run_move(self, current, fix):
        """Move a Ping the autopilot reads to the BlueOS Ping service, putting everything back if it fails."""
        sysid, n, device = current['autopilot']['system'], fix['serial'], fix['device']
        changes = {c['param']: c['to'] for c in fix['changes']}
        before_params = read_params(sysid, list(changes))
        before_serials = autopilot_serial_list()
        before_ignored = ping_ignored_ports()
        types = {k: v[1] for k, v in before_params.items()}
        try:
            self._set_fix('running', f'Taking {device} away from the autopilot and setting it to use the BlueOS Ping service…')
            set_params(sysid, changes, types)
            letter = next(s['port'] for s in before_serials if s.get('endpoint') == device)
            set_autopilot_serials([s for s in before_serials if s.get('port') != letter])
            if device in before_ignored:
                set_ping_ignored_ports([p for p in before_ignored if p != device])
            self._set_fix('running', 'Restarting the autopilot so it lets go of the port…')
            restart_autopilot()
            _wait_for_autopilot(sysid)
            self._set_fix('running', f'Restarting the BlueOS Ping service so it looks for the Ping on {device}…')
            error = sonar_watchdog.restart_ping_service()
            if error:
                raise SetupError(error)
            end = time.time() + 60
            found = None
            while time.time() < end and not found:
                time.sleep(3)
                sensors, _ = ping_service_sensors()
                found = next((s for s in sensors or [] if s['port'] == device), None)
            if not found:
                raise SetupError(f"BlueOS didn't find the Ping on {device}")
            if not found['mavlink']:
                enable_ping_mavlink(device)
            self._set_fix('running', 'Waiting for the first readings from the BlueOS Ping service…')
            end = time.time() + 20
            source = None
            while time.time() < end:
                time.sleep(2)
                source = choose_source(depth_sources(vehicles_tree()))
                if source and source['kind'] == 'blueos_ping':
                    break
            if not (source and source['kind'] == 'blueos_ping'):
                raise SetupError('The BlueOS Ping service found the Ping, but no readings arrived')
        except Exception as e:
            reason = str(e) if isinstance(e, SetupError) else f'{type(e).__name__}: {e}'
            self._set_fix('running', f'{reason}. Putting the previous setup back…')
            # Every step is tried even if one fails (e.g. the Ping service is down), autopilot first, so as much
            # as possible is restored; whatever couldn't be is named.
            failed = []
            for what, step in (('autopilot parameters', lambda: set_params(sysid, {k: v[0] for k, v in before_params.items()}, types)),
                               ("autopilot's serial ports", lambda: set_autopilot_serials(before_serials)),
                               ('autopilot restart', lambda: (restart_autopilot(), _wait_for_autopilot(sysid))),
                               ("Ping service's ignored ports", lambda: set_ping_ignored_ports(before_ignored))):
                try:
                    step()
                except Exception as e2:
                    failed.append(f'{what} ({e2})')
            restored = ('The previous setup is back, with the autopilot reading the Ping.' if not failed else
                        'Could not put back: ' + '; '.join(failed) + '. Check these in BlueOS.')
            result = diagnose(apply_auto=True)
            with self._lock:
                self._latest = result
            self._set_fix('failed', f'{reason}. {restored}')
            if self._on_change:
                self._on_change()
            return
        result = diagnose(apply_auto=True)
        with self._lock:
            self._latest = result
        self._set_fix('done', f"Done: the BlueOS Ping service now reads the Ping on {device}, {source['hz']} times a second, "
                              'and the autopilot uses its readings.')
        if self._on_change:
            self._on_change()

    def _set_fix(self, state, message):
        with self._lock:
            self._fix.update(state=state, message=message, at=time.time())

    def _run_fix(self, fix_id):
        try:
            current = diagnose(apply_auto=False)
            fix = next((p['fix'] for p in current['problems'] if p.get('fix') and p['fix']['id'] == fix_id), None)
            if not fix:
                self._set_fix('done', 'Nothing to fix any more.')
                return
            if fix['blocked']:
                self._set_fix('failed', fix['blocked'])
                return
            if fix_id == 'move_to_blueos':
                self._run_move(current, fix)
                return
            sysid = current['autopilot']['system']
            changes = {c['param']: c['to'] for c in fix['changes']}
            types = {}
            for name, (_, ptype) in read_params(sysid, list(changes)).items():
                types[name] = ptype
            self._set_fix('running', 'Changing ' + ', '.join(f'{k} to {v}' for k, v in changes.items()) + '…')
            set_params(sysid, changes, types)
            self._set_fix('running', 'Restarting the autopilot so the new settings take effect…')
            restart_autopilot()
            _wait_for_autopilot(sysid)
            time.sleep(5)                       # let the rangefinder start
            result = diagnose(apply_auto=True)
            with self._lock:
                self._latest = result
            ok = not any(p.get('fix') and p['fix']['id'] == fix_id for p in result['problems'])
            self._set_fix('done' if ok else 'failed', 'Done: the autopilot restarted with the new settings.' if ok
                          else 'The autopilot restarted, but the problem is still there. See the checks below.')
            if self._on_change:
                self._on_change()
        except Exception as e:
            self._set_fix('failed', f'{e}' if isinstance(e, SetupError) else f'The fix failed ({type(e).__name__}: {e})')
