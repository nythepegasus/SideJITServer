import atexit
import asyncio
import datetime
import json
import logging
import multiprocessing
import os
import plistlib
import signal
import socket
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from sys import exit
from time import sleep
from urllib.parse import urlparse, parse_qs

import click
from zeroconf import IPVersion, InterfaceChoice, ServiceInfo, Zeroconf

from pymobiledevice3.common import get_home_folder
from pymobiledevice3.remote.common import TunnelProtocol
from pymobiledevice3.exceptions import AlreadyMountedError
from pymobiledevice3.usbmux import list_devices, select_devices_by_connection_type
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.installation_proxy import InstallationProxyService
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.process_control import ProcessControl

from pymobiledevice3.tunneld.api import get_tunneld_devices, TUNNELD_DEFAULT_ADDRESS
from pymobiledevice3.tunneld.server import TunneldRunner
from pymobiledevice3.services.mobile_image_mounter import auto_mount_personalized

from pymobiledevice3._version import __version__ as pymd_ver
from SideJITServer._version import __version__


class SideStoreLogFormatter(logging.Formatter):
    LEVEL_TAGS = {
        logging.DEBUG: '[D]:',
        logging.INFO: '[D]:',
        logging.WARNING: '[W]:',
        logging.ERROR: '[E]:',
        logging.CRITICAL: '[E]:',
    }

    def format(self, record):
        dt = datetime.datetime.fromtimestamp(record.created)
        ms = int(record.msecs)
        time_str = dt.strftime('%Y-%m-%dT%H:%M:%S') + f'.{ms:03d}'
        level_tag = self.LEVEL_TAGS.get(record.levelno, '[D]:')
        message = record.getMessage()
        return f"{time_str} {level_tag} {message}"


BONJOUR_SERVICE_NAME = "SideJITServer"
BONJOUR_SERVICE_TYPES = [
    "_http._tcp.local.",
]
BONJOUR_PROPERTIES = {'path': '/SideJITServer/'}

devs = []
devs_lock = threading.RLock()
log_handler = logging.StreamHandler(sys.stdout)
log_handler.setFormatter(SideStoreLogFormatter())
root_logger = logging.getLogger()
root_logger.handlers = [log_handler]
root_logger.setLevel(logging.WARNING)
logging.getLogger("zeroconf").setLevel(logging.ERROR)


class App:
    __slots__ = ('name', 'bundle', 'pid')

    def __init__(self, name: str, bundle: str, pid: int = -1):
        self.name = name
        self.bundle = bundle 
        self.pid = pid

    def __repr__(self):
        return f"App<'{self.name}', {self.pid}>"

    def asdict(self):
        return {"name": self.name, "bundle": self.bundle, "pid": self.pid}

class Device:
    __slots__ = ('handle', 'name', 'udid', 'apps', 'all_apps')

    def __init__(self, handle, name: str, udid: str, apps: list[App], all_apps: list[App] | None = None):
        self.handle = handle
        self.name = name
        self.udid = udid
        self.apps = apps
        self.all_apps = all_apps

    def __repr__(self):
        return f"Device<'{self.udid}', {self.apps}>"

    async def async_refresh_apps(self) -> "Device":
        try:
            async with InstallationProxyService(self.handle) as installation_proxy:
                apps = await installation_proxy.get_apps()
            if isinstance(self.all_apps, list):
                all_apps = {
                    apps[app].get('CFBundleDisplayName') or apps[app].get('CFBundleName') or app: app
                    for app in apps
                }
                self.all_apps = [App(name, bundle) for name, bundle in all_apps.items()]
            filtered_apps = {
                apps[app].get('CFBundleDisplayName') or apps[app].get('CFBundleName') or app: app
                for app in apps
                if 'Entitlements' in apps[app]
                and 'get-task-allow' in apps[app]['Entitlements']
                and apps[app]['Entitlements']['get-task-allow']
            }
            self.apps = [App(name, bundle) for name, bundle in filtered_apps.items()]
        except Exception as e:
            logging.error(f"Failed to refresh apps for {self.udid}: {e}")
        return self

    def refresh_apps(self) -> "Device":
        return asyncio.run(self.async_refresh_apps())

    async def async_launch_app(self, bundle_id: str, sus: bool = False) -> int:
        async with DvtProvider(self.handle) as dvt, ProcessControl(dvt) as process_control:
            return await process_control.launch(
                bundle_id=bundle_id,
                arguments=[],
                kill_existing=False,
                start_suspended=sus,
                environment={}
            )

    def launch_app(self, bundle_id: str, sus: bool = False) -> int:
        return asyncio.run(self.async_launch_app(bundle_id, sus))

    def enable_jit(self, name: str):
        apps = [a for a in self.apps if a.name == name or a.bundle == name or a.bundle.startswith(name) or name.startswith(a.bundle)]
        if len(apps) == 0:
            return f"Could not find {name!r}!"
        app = apps[0]

        try:
            current_pid = self.launch_app(app.bundle)
            if app.pid > 0 and app.pid == current_pid:
                return f"JIT already enabled for {name!r}!"
        except Exception as e:
            logging.debug(f"Launch check note: {e}")

        try:
            service_name = "com.apple.internal.dt.remote.debugproxy"
            if hasattr(self.handle, 'get_service_port'):
                port = self.handle.get_service_port(service_name)
                host = getattr(self.handle, 'service', None) and self.handle.service.address[0] or "127.0.0.1"
            else:
                port = self.handle.get_service_port(service_name)
                host = getattr(self.handle, 'service', None) and self.handle.service.address[0] or "127.0.0.1"

            app.pid = self.launch_app(app.bundle, sus=True)

            debugserver = (host, port)
            s = socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(10.0)
            logging.info(f"Connecting to [{host}]:{port}")
            s.connect(debugserver)

            s.sendall(b'$QStartNoAckMode#b0')
            logging.info(f"StartNoAckMode: {s.recv(4).decode()}")

            s.sendall(b'$QSetDetachOnError:1#f8')
            logging.info(f"SetDetachOnError: {s.recv(8).decode()}")

            logging.info(f"Attaching to process {app.pid}..")
            s.sendall(f'$vAttach;{app.pid:x}#38'.encode())
            out = s.recv(16).decode()
            logging.info(f"Attach: {out}")

            if out.startswith('$T11thread') or '+' in out:
                s.sendall(b'$D#44')
                new = s.recv(16)
                if any(x in new for x in (b'$T11thread', b'$OK#00', b'+')):
                    logging.info("Process continued and detached!")
                    logging.info(f"JIT enabled for process {app.pid} at [{host}]:{port}!")
                else:
                    logging.info(f"Failed to detach process {app.pid}")
            else:
                logging.info(f"Failed to attach process {app.pid}")

            s.close()
            return f"Enabled JIT for '{app.name}'!"
        except Exception as e:
            logging.error(f"Failed to enable JIT: {e}")
            return f"Failed to enable JIT for '{app.name}': {e}"

    def asdict(self):
        return {self.name: [a.asdict() for a in self.apps]}

async def async_refresh_devs(enable_all_apps: bool = False):
    global devs
    new_devs = []
    seen_udids = set()

    is_macos = sys.platform == 'darwin'

    # 1. Check tunneld devices (if non-macOS)
    if not is_macos:
        try:
            tunneld_devs = await get_tunneld_devices()
            for dev in tunneld_devs:
                udid = getattr(dev, 'udid', None) or getattr(dev, 'serial', None) or "???"
                if udid in seen_udids:
                    continue
                seen_udids.add(udid)
                try:
                    await auto_mount_personalized(dev)
                except Exception:
                    pass
                try:
                    name = getattr(dev, 'name', None) or "iPhone"
                    d = Device(dev, name, udid, [], [] if enable_all_apps else None)
                    await d.async_refresh_apps()
                    new_devs.append(d)
                    logging.info(f"Discovered device {d.udid} via tunneld ({len(d.apps)} JIT apps)")
                except Exception as e:
                    logging.error(f"Failed to load tunneld device: {e}")
        except Exception as e:
            logging.debug(f"tunneld query note: {e}")

    # 2. Check direct usbmuxd devices (macOS native or USB connected)
    try:
        mux_devs = await list_devices()
        for dev_entry in mux_devs:
            serial = getattr(dev_entry, 'serial', None)
            if serial and serial not in seen_udids:
                seen_udids.add(serial)
                try:
                    lockdown = await create_using_usbmux(serial=serial, autopair=True)
                    try:
                        await auto_mount_personalized(lockdown)
                    except Exception:
                        pass
                    name = getattr(lockdown, 'name', None) or "iPhone"
                    d = Device(lockdown, name, serial, [], [] if enable_all_apps else None)
                    await d.async_refresh_apps()
                    new_devs.append(d)
                    logging.info(f"Discovered device {d.udid} via usbmuxd ({len(d.apps)} JIT apps)")
                except Exception as e:
                    logging.debug(f"Direct usbmuxd attach note for {serial}: {e}")
    except Exception as e:
        logging.debug(f"usbmux query note: {e}")
    
    with devs_lock:
        devs = new_devs

def refresh_devs(enable_all_apps: bool = False):
    asyncio.run(async_refresh_devs(enable_all_apps))

def get_device(udid: str):
    with devs_lock:
        d = [d for d in devs if d.udid == udid]
        return None if len(d) != 1 else d[0]

class SimpleHTTPRequestHandler(BaseHTTPRequestHandler):
    ENABLE_SHOW_INSTALLED = False

    def log_message(self, format, *args):
        client_ip = self.client_address[0] if self.client_address else "unknown"
        logging.info(f"[HTTP] {client_ip} - {format % args}")

    def _send_json_response(self, status_code, data):
        self.send_response(status_code)
        self.send_header('Content-type', 'application/json')
        self.end_headers()
        serialized = json.dumps(data)
        client_ip = self.client_address[0] if self.client_address else "unknown"
        logging.info(f"[{client_ip}] {self.command} {self.path} -> {status_code}: {serialized}")
        self.wfile.write(serialized.encode())

    def do_GET(self):
        parsed_path = urlparse(self.path)
        path_parts = parsed_path.path.strip('/').split('/')
        if path_parts and path_parts[0] == 'SideJITServer':
            path_parts = path_parts[1:] if len(path_parts) > 1 else ['']

        status_code = 200
        response = {}

        match path_parts:
            case ['']:
                with devs_lock:
                    response = {d.name: d.udid for d in devs} if devs else {"ERROR": "Could not find any device!"}
            case ['ver']:
                response = {"pymobiledevice3": pymd_ver, "SideJITServer": __version__}
            case ['re']:
                refresh_devs()
                response = {"OK": "Refreshed!"}
            case [device_id] if device := get_device(device_id):
                response = [a.asdict() for a in device.apps]
            case [device_id, 'all_apps'] if device := get_device(device_id):
                device.refresh_apps()
                if not self.ENABLE_SHOW_INSTALLED:
                    status_code = 511
                    response = {"ERROR": "Did you forget to enable the debug flag?"}
                else:
                    response = [a.asdict() for a in device.all_apps]
            case [device_id, 're'] if device := get_device(device_id):
                device.refresh_apps()
                response = {"OK": "Refreshed app list!"}
            case [device_id, action] if device := get_device(device_id):
                result = device.enable_jit(action)
                response = result
            case _:
                status_code = 404
                response = {"ERROR": "Invalid path or could not find device!"}

        self._send_json_response(status_code, response)
            
def start_tunneld_proc():
    TunneldRunner.create(TUNNELD_DEFAULT_ADDRESS[0], TUNNELD_DEFAULT_ADDRESS[1],
                         protocol=TunnelProtocol('tcp'), mobdev2_monitor=True, usb_monitor=True, wifi_monitor=True, usbmux_monitor=True)

def prompt_device_list(device_list):
    try:
        import questionary
        answer = questionary.select("Choose device:", choices=[str(d) for d in device_list]).ask()
        if answer is None:
            raise KeyboardInterrupt()
        for d in device_list:
            if str(d) == answer:
                return d
        return device_list[0]
    except ImportError:
        return device_list[0]

zeroconf_instance = None
active_service_infos = []
tunneld_process = None

dnssd_processes = []

def cleanup():
    global tunneld_process, zeroconf_instance, active_service_infos, dnssd_processes
    for proc in dnssd_processes:
        try:
            proc.terminate()
        except Exception:
            pass
    dnssd_processes.clear()

    if zeroconf_instance is not None:
        zc = zeroconf_instance
        zeroconf_instance = None
        for svc in active_service_infos:
            try:
                zc.unregister_service(svc)
            except Exception:
                pass
        try:
            zc.close()
        except Exception:
            pass

    if tunneld_process is not None and tunneld_process.is_alive():
        try:
            tunneld_process.terminate()
        except Exception:
            pass
        tunneld_process = None

atexit.register(cleanup)

def create_service(port=8080):
    global zeroconf_instance, active_service_infos, dnssd_processes
    if sys.platform == 'darwin':
        for stype in BONJOUR_SERVICE_TYPES:
            clean_type = stype.replace('.local.', '').rstrip('.')
            logging.info(f"Registering mDNS service {BONJOUR_SERVICE_NAME}.{stype} ({stype})")
            try:
                proc = subprocess.Popen(
                    ["dns-sd", "-R", BONJOUR_SERVICE_NAME, clean_type, "local.", str(port), "path=/SideJITServer/"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                dnssd_processes.append(proc)
            except Exception as e:
                logging.debug(f"dns-sd registration note: {e}")
        logging.info("Bonjour services registered successfully")
        return

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("1.1.1.1", 80))
        ip_address = s.getsockname()[0]
    except Exception:
        ip_address = "127.0.0.1"
    finally:
        s.close()

    parsed_ip = socket.inet_aton(ip_address)
    host_target = f"{socket.gethostname().split('.')[0]}.local."
    active_service_infos = [
        ServiceInfo(
            stype,
            f"{BONJOUR_SERVICE_NAME}.{stype}",
            addresses=[parsed_ip],
            port=port,
            properties=BONJOUR_PROPERTIES,
            server=host_target,
        )
        for stype in BONJOUR_SERVICE_TYPES
    ]

    try:
        zeroconf_instance = Zeroconf(interfaces=InterfaceChoice.All)
        for svc in active_service_infos:
            logging.info(f"Registering mDNS service {svc.name} ({svc.type})")
            zeroconf_instance.register_service(svc, allow_name_change=True)
        logging.info("Bonjour services registered successfully")
    except Exception as e:
        logging.debug(f"Bonjour registration note: {e}")
    
def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("1.1.1.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def write_pairing(dir, udid):
    with open(get_home_folder() / f"{udid}.plist", 'rb') as f:
        data = plistlib.load(f)
        data["UDID"] = udid
        with open(f"{dir}{udid}.plist", "wb") as f:
            plistlib.dump(data, f, fmt=plistlib.FMT_XML)

@click.command()
@click.option('-P', '--port', default=8080, help='Set the server port')
@click.option('-V', '--version', is_flag=True, default=False, help='Prints the versions of pymobiledevice3 and SideJITServer')
@click.option('-i', '--show-installed', is_flag=True, default=False, help='Enables the debug route of all installed apps for the web server')
@click.option('-T', '--timeout', default=5, help='The number of seconds to wait for the pymd3 admin tunnel')
@click.option('-v', '--verbose', default=0, count=True, help='Increase verbosity (-v for INFO, -vv for DEBUG)')
@click.option('-p', '--pair', is_flag=True, default=False, help='Alternate pairing mode, will wait to pair to 1 device')
@click.option('-f', '--file', default=None, help='Directory to output pairing file to')
@click.option('-t', '--tunnel', is_flag=True, default=False, help='This will not launch the tunnel task! You must manually start it')
def start_server(verbose, timeout, port, show_installed, pair, version, file, tunnel):
    global devs, tunneld_process
    if version:
        click.echo(f"pymobiledevice3: {pymd_ver}" + "\n" + f"SideJITServer: {__version__}")
        exit(0)

    try:
        log_levels = [logging.INFO, logging.INFO, logging.DEBUG]
        verbosity_level = min(len(log_levels) - 1, verbose)
        root_logger.setLevel(log_levels[verbosity_level])

        is_macos = sys.platform == 'darwin'

        if is_macos:
            click.echo(
                "\nmacOS environment detected — using native direct connection\n"
                "      (no kernel tunnel required, sudo not required).      \n"
            )
        elif not tunnel:
            logging.info("Non-macOS environment detected — starting CoreDevice tunnel...")
            try:
                tunneld_process = multiprocessing.Process(target=start_tunneld_proc)
                tunneld_process.start()
                sleep(timeout)
                logging.info("CoreDevice tunnel is active.")
            except PermissionError:
                logging.error(
                    "Permission Error: Starting a network tunnel on Linux/Docker requires root privileges. "
                    "Please run with sudo or start 'sudo pymobiledevice3 remote tunneld' separately."
                )
                exit(1)
            except Exception as e:
                logging.warning(f"Note: Could not automatically start tunnel process ({e}).")

        if pair:
            logging.info("Attempting to pair to a device! (Ctrl+C to stop)")
            async def _pair_flow():
                devices = await select_devices_by_connection_type(connection_type='USB')
                while len(devices) == 0:
                    devices = await select_devices_by_connection_type(connection_type='USB')
                    logging.info("Waiting for USB devices...")
                    sleep(3)

                paired_devs = [await create_using_usbmux(serial=device.serial, autopair=False) for device in devices]
                if len(devices) > 1:
                    chosen = prompt_device_list(paired_devs)
                else:
                    chosen = paired_devs[0]
                await chosen.pair()
                return chosen

            paired_dev = asyncio.run(_pair_flow())
            if file:
                logging.info(f"Writing {file}{paired_dev.udid}.plist!")
                write_pairing(file, paired_dev.identifier)
            if "y" not in input("Continue? [y/N]: ").lower():
                exit(0)

        refresh_devs(show_installed)

        if file:
            with devs_lock:
                current_devs = list(devs)
            if len(current_devs) > 1:
                dev = prompt_device_list(current_devs)
            else:
                dev = current_devs[0]
            logging.info(f"Writing {file}{dev.udid}.plist!")
            write_pairing(file, dev.udid)

        create_service(port)
        
        SimpleHTTPRequestHandler.ENABLE_SHOW_INSTALLED = show_installed
        server = ThreadingHTTPServer(('0.0.0.0', port), SimpleHTTPRequestHandler)
        local_ip = get_local_ip()
        logging.info(f"Server started on http://{local_ip}:{port}")
        
        try:
            server.serve_forever()
        finally:
            try:
                server.server_close()
            except Exception:
                pass
    except (KeyboardInterrupt, SystemExit):
        sys.stdout.write("\n")
        sys.stdout.flush()
    finally:
        cleanup()
        logging.info("Server stopped.")
        os._exit(0)
    
