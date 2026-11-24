from fastapi import FastAPI, HTTPException, Response, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from pathlib import Path
from typing import List, Optional
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time

import proxmox_cluster
import setup_assets
import template_builder
import terraform_runner
from setup_assets import PROXMOX_ISO_DIR

# 1. Opret FastAPI app
app = FastAPI()
app.include_router(setup_assets.router)

# 2. Definer Base paths
BASE_DIR = Path(__file__).resolve().parent.parent
STORAGE_DIR = BASE_DIR / "storage"
ISO_DIR = STORAGE_DIR / "isos"
EXTRACTED_DIR = STORAGE_DIR / "extracted"
DISCOVERY_DIR = STORAGE_DIR / "discovery"
TFTP_DIR = STORAGE_DIR / "tftpboot"
DISCOVERY_ISO_NAME = "ubuntu-live.iso"
# 3. Opret mapper på disken
ISO_DIR.mkdir(parents=True, exist_ok=True)
EXTRACTED_DIR.mkdir(parents=True, exist_ok=True)
DISCOVERY_DIR.mkdir(parents=True, exist_ok=True)
TFTP_DIR.mkdir(parents=True, exist_ok=True)
# Proxmox-ISO'er ligger i storage/isos/proxmox, Ubuntu (discovery) i storage/isos/ubuntu.
setup_assets.migrate_isos()

# 4. Mount statiske routes
app.mount("/proxmox/discovery", StaticFiles(directory=DISCOVERY_DIR), name="discovery")
app.mount("/proxmox/extracted", StaticFiles(directory=EXTRACTED_DIR), name="extracted")
# Proxmox-noderne henter cloud imaget herfra, når VM-templaten bygges i Step 2.
app.mount("/proxmox/cloudimg", StaticFiles(directory=setup_assets.CLOUDIMG_DIR), name="cloudimg")

dnsmasq_process = None

# Tælles op ved "start forfra". Baggrundsjobs (cluster, template, installer) husker værdien ved start
# og stopper ved næste skridt, hvis den har ændret sig - så de ikke fortsætter mod en ny session.
reset_generation = 0


class SessionReset(Exception):
    pass


def ensure_generation(generation: Optional[int]):
    if generation is not None and generation != reset_generation:
        raise SessionReset()


def normalize_mac(mac: str) -> str:
    compact_mac = mac.strip().lower().replace(":", "").replace("-", "")
    if len(compact_mac) != 12 or any(character not in "0123456789abcdef" for character in compact_mac):
        raise ValueError(f"Ugyldig MAC-adresse: {mac}")
    return ":".join(compact_mac[index:index + 2] for index in range(0, 12, 2))


def detect_interface_network(interface: str, required_leases: int) -> tuple[str, str, str, str, int]:
    """Returns the local address, netmask, DHCP range, and prefix of the PXE NIC."""
    result = subprocess.run(["ip", "-o", "-4", "addr", "show", "dev", interface], capture_output=True, text=True, check=False)
    match = re.search(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", result.stdout)
    if not match:
        raise HTTPException(status_code=400, detail=f"Kunne ikke finde en IPv4-adresse på interface '{interface}'. Er kablet sat i, og er interfacet korrekt?")
    network_interface = ipaddress.IPv4Interface(match.group(1))
    network = network_interface.network
    first_host = int(network.network_address) + 1
    last_host = int(network.broadcast_address) - 1
    server_address = int(network_interface.ip)
    default_route = subprocess.run(
        ["ip", "route", "show", "default", "dev", interface], capture_output=True, text=True, check=False
    ).stdout
    gateway_match = re.search(r"via (\d+\.\d+\.\d+\.\d+)", default_route)
    reserved_addresses = {server_address}
    if gateway_match:
        reserved_addresses.add(int(ipaddress.IPv4Address(gateway_match.group(1))))

    pool_candidates = []
    candidate_start = None
    for address in range(first_host, last_host + 2):
        if address <= last_host and address not in reserved_addresses:
            candidate_start = address if candidate_start is None else candidate_start
            continue
        if candidate_start is not None:
            pool_candidates.append((candidate_start, address - 1))
            candidate_start = None

    pool_candidates.sort(key=lambda candidate: (candidate[0] <= server_address, -candidate[1] + candidate[0]))
    pool_start, pool_end = next(
        (candidate for candidate in pool_candidates if candidate[1] - candidate[0] + 1 >= required_leases),
        (None, None),
    )
    if pool_start is None:
        raise HTTPException(status_code=400, detail=f"Interface '{interface}' har ikke nok ledige IPv4-adresser til DHCP.")

    return (
        str(network_interface.ip),
        str(network.netmask),
        str(ipaddress.IPv4Address(pool_start)),
        str(ipaddress.IPv4Address(pool_end)),
        network.prefixlen,
    )


def resolve_pxe_interface(interface: Optional[str]) -> str:
    if interface:
        return interface
    result = subprocess.run(["ip", "-o", "-4", "addr", "show", "scope", "global", "up"], capture_output=True, text=True, check=False)
    interfaces = list(dict.fromkeys(re.findall(r"^\d+:\s+([^\s:]+)", result.stdout, re.MULTILINE)))
    if len(interfaces) != 1:
        raise HTTPException(status_code=400, detail="Kunne ikke vælge PXE-interface automatisk. Angiv præcis ét aktivt IPv4-interface.")
    return interfaces[0]


# --- ISO Endpoint ---
@app.get("/api/proxmox/versions")
def list_proxmox_versions():
    iso_files = [f.name for f in PROXMOX_ISO_DIR.glob("*.iso")]
    return {"status": "success", "versions": sorted(iso_files, reverse=True)}


# --- Step 1 Datamodeller & Endpoints ---
SESSION_DIR = Path(os.environ.get("PORTAL_SESSION_DIR", "/tmp/portal_pxe"))
SESSION_FILE = SESSION_DIR / "nodes.json"
SECRETS_FILE = SESSION_DIR / "secrets.json"
# Noder afbrudt af "start forfra" - ligger uden for /tmp, så det overlever en genstart af serveren.
ABORTED_FILE = STORAGE_DIR / "aborted-nodes.json"
# Genereret af Step 2 - indeholder IP'er og SSH-nøgler, så de slettes ved "start forfra".
TERRAFORM_FILE = BASE_DIR / "terraform" / "main.tf"
ANSIBLE_VARS_FILE = BASE_DIR / "ansible" / "group_vars" / "all.json"
session_lock = threading.RLock()
cluster_thread: Optional[threading.Thread] = None
prepare_thread: Optional[threading.Thread] = None
template_thread: Optional[threading.Thread] = None

INSTALLED_STATES = {"installed", "ready", "clustered", "ceph_ready"}
# Kun noder i disse tilstande må få installeren/svarfilen - alt andet (inkl. "error") booter lokal disk.
INSTALLABLE_STATES = {"waiting_install", "install_requested", "installing"}
READY_STATES = {"ready", "clustered", "ceph_ready"}
KEYBOARDS = {"de", "de-ch", "dk", "en-gb", "en-us", "es", "fi", "fr", "fr-be", "fr-ca", "fr-ch", "hu", "is", "it",
             "jp", "lt", "mk", "nl", "no", "pl", "pt", "pt-br", "se", "si", "tr"}
HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
DOMAIN_RE = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
MAC_RE = re.compile(r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})")


class DisksInfo(BaseModel):
    name: str        # f.eks. "nvme0n1" eller "sda"
    size: str        # f.eks. "500G"
    model: str       # f.eks. "SAMSUNG MZQL2960"
    serial: str = ""


class BareMetalNode(BaseModel):
    hostname: str
    mac_address: str
    ip: str
    disk: str = "sda"
    enable_ceph: bool = False
    ceph_disks: List[str] = []
    discovered_disks: List[DisksInfo] = []


class Step1Data(BaseModel):
    interface: Optional[str] = None
    gateway: str = ""
    dns: str = ""
    root_password: str = ""
    selected_iso: str
    domain: str = "lab.local"
    mailto: str = "admin@lab.local"
    filesystem: str = "ext4"
    keyboard: str = "dk"
    country: str = "dk"
    timezone: str = "Europe/Copenhagen"
    create_cluster: bool = False
    cluster_name: str = "pve-cluster"
    ceph_pool: str = "ceph-vm"
    ceph_size: int = 3
    ceph_min_size: int = 2
    nodes: list[BareMetalNode]


class FirstBootResult(BaseModel):
    ok: bool
    message: str = ""


def load_session() -> Optional[dict]:
    with session_lock:
        if not SESSION_FILE.exists():
            return None
        with open(SESSION_FILE) as f:
            return json.load(f)


def save_session(data: dict):
    with session_lock:
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        tmp_file = SESSION_FILE.with_suffix(".tmp")
        with open(tmp_file, "w") as f:
            json.dump(data, f, indent=2)
        tmp_file.replace(SESSION_FILE)


def load_password() -> str:
    try:
        with open(SECRETS_FILE) as f:
            return json.load(f).get("root_password", "")
    except FileNotFoundError:
        return ""


def save_password(password: str):
    # Root password holdes ude af nodes.json (som er læsbar for alle) og gemmes med mode 0600.
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(SECRETS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"root_password": password}, f)
    os.chmod(SECRETS_FILE, 0o600)


def find_node(session: dict, macs) -> Optional[dict]:
    wanted = {m.lower() for m in macs}
    return next((n for n in session.get("nodes", []) if n["mac_address"].lower() in wanted), None)


def node_for_request(session: dict, mac: str, request: Request) -> Optional[dict]:
    """Find noden via MAC, eller via klientens IP (hver node har fast IP via dhcp-host) hvis MAC mangler."""
    node = find_node(session, [mac]) if mac else None
    if not node and request.client:
        node = next((n for n in session.get("nodes", []) if n.get("ip") == request.client.host), None)
    return node


def update_node(mac: str, generation: Optional[int] = None, **fields) -> Optional[dict]:
    with session_lock:
        ensure_generation(generation)
        session = load_session()
        if not session:
            return None
        node = find_node(session, [mac])
        if node:
            node.update(fields)
            save_session(session)
        return node


def update_session(generation: Optional[int] = None, **fields):
    with session_lock:
        ensure_generation(generation)
        session = load_session()
        if session:
            session.update(fields)
            save_session(session)


def update_cluster(generation: Optional[int] = None, **fields):
    with session_lock:
        ensure_generation(generation)
        session = load_session()
        if not session:
            return
        cluster = session.setdefault("cluster", {})
        if "log" in fields:
            cluster.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {fields.pop('log')}")
            cluster["log"] = cluster["log"][-50:]
        cluster.update(fields)
        save_session(session)


def update_template(generation: Optional[int] = None, **fields):
    with session_lock:
        ensure_generation(generation)
        session = load_session()
        if not session:
            return
        template = session.setdefault("template", {})
        if "log" in fields:
            template.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {fields.pop('log')}")
            template["log"] = template["log"][-50:]
        template.update(fields)
        save_session(session)


def server_url(session: dict) -> str:
    return f"http://{session['server_address']}:8000"


# Parametre fra 'prepare-iso --pxe-loader ipxe'; ISO'en indlæses som ekstra initrd med navnet proxmox.iso.
INSTALLER_CMDLINE = "ramdisk_size=16777216 rw quiet splash=silent proxmox-start-auto-installer"


def auto_installer_dir(version: str) -> Path:
    return EXTRACTED_DIR / f"{version}-auto"


def prepare_proxmox_installer(iso_path: Path, version: str, answer_url: str):
    """Laver PXE-filer (vmlinuz, initrd.img, proxmox.iso) med svarfil-URL indbygget via proxmox-auto-install-assistant."""
    target = auto_installer_dir(version)
    marker = target / "answer-url.txt"
    if marker.exists() and marker.read_text().strip() == answer_url and all(
        (target / name).exists() for name in ("vmlinuz", "initrd.img", "proxmox.iso")
    ):
        return
    if not shutil.which("proxmox-auto-install-assistant") or not shutil.which("xorriso"):
        raise RuntimeError("proxmox-auto-install-assistant/xorriso mangler - kør install.sh igen.")

    # Arbejdsmappen skal ligge på disk - /tmp er ofte en lille tmpfs, og ISO'en kopieres undervejs.
    work_dir = EXTRACTED_DIR / f".{version}-work"
    shutil.rmtree(work_dir, ignore_errors=True)
    (work_dir / "out").mkdir(parents=True)
    try:
        result = subprocess.run(
            ["proxmox-auto-install-assistant", "prepare-iso", str(iso_path),
             "--fetch-from", "http", "--url", answer_url, "--pxe",
             "--output", str(work_dir / "out"), "--tmp", str(work_dir)],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"prepare-iso fejlede: {(result.stderr or result.stdout).strip()[-500:]}")
        out = work_dir / "out"
        prepared_iso = next(out.glob("*.iso"), None)
        if not (out / "vmlinuz").exists() or not (out / "initrd.img").exists() or not prepared_iso:
            raise RuntimeError("prepare-iso lavede ikke vmlinuz/initrd.img/iso.")
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        shutil.move(str(out / "vmlinuz"), target / "vmlinuz")
        shutil.move(str(out / "initrd.img"), target / "initrd.img")
        shutil.move(str(prepared_iso), target / "proxmox.iso")
        for path in target.iterdir():
            path.chmod(0o644)
        marker.write_text(answer_url)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def run_prepare(iso_path: Path, version: str, answer_url: str, generation: int):
    try:
        prepare_proxmox_installer(iso_path, version, answer_url)
        update_session(generation, phase="installing", phase_message="Proxmox installer klar - noderne genstarter og installerer.")
    except SessionReset:
        pass
    except Exception as error:
        try:
            update_session(generation, phase="error", phase_message=f"Kunne ikke forberede Proxmox installer: {error}")
        except SessionReset:
            pass


CLUSTER_ATTEMPTS = 4
CLUSTER_RETRY_DELAY = 30


def run_cluster_build(generation: int):
    session = load_session()
    password = load_password()
    log = lambda message: update_cluster(generation, message=message, log=message)
    try:
        update_cluster(generation, status="running", message="Opretter cluster...", log="Starter cluster-opsætning")
        # Hvert trin tjekker hvad der allerede findes, så et nyt forsøg fortsætter hvor det forrige stoppede.
        for attempt in range(1, CLUSTER_ATTEMPTS + 1):
            try:
                proxmox_cluster.build_cluster(
                    session,
                    password,
                    log=log,
                    set_node_status=lambda mac, status, message: update_node(mac, generation, status=status, status_message=message),
                )
                break
            except proxmox_cluster.PermanentError:
                raise
            except proxmox_cluster.ProxmoxError as error:
                if attempt == CLUSTER_ATTEMPTS:
                    raise
                log(f"Midlertidig fejl: {error} - prøver igen om {CLUSTER_RETRY_DELAY} sek. "
                    f"(forsøg {attempt + 1}/{CLUSTER_ATTEMPTS})")
                time.sleep(CLUSTER_RETRY_DELAY)
        with_ceph = any(n.get("enable_ceph") for n in session["nodes"])
        update_cluster(generation, status="done", message="Cluster og Ceph er klar." if with_ceph else "Cluster er klar.", log="Færdig")
    except SessionReset:
        pass
    except Exception as error:
        try:
            update_cluster(generation, status="error", message=f"Fejl: {error}", log=f"Fejl: {error}")
        except SessionReset:
            pass


def maybe_start_cluster_build(force: bool = False):
    global cluster_thread
    with session_lock:
        session = load_session()
        if not session or not session.get("create_cluster"):
            return
        if cluster_thread and cluster_thread.is_alive():
            return
        if session.get("cluster", {}).get("status") in ("running", "done") and not force:
            return
        if not all(node.get("status") in READY_STATES for node in session["nodes"]):
            return
        update_cluster(status="running", message="Starter...")
        cluster_thread = threading.Thread(target=run_cluster_build, args=(reset_generation,), daemon=True)
        cluster_thread.start()


def validate_install(data: Step1Data, server_address: str, prefix_len: int, previous: dict):
    errors = []
    network = ipaddress.IPv4Interface(f"{server_address}/{prefix_len}").network
    if len(data.root_password) < 8:
        errors.append("Root password skal være mindst 8 tegn.")
    for label, value in (("Gateway", data.gateway), ("DNS", data.dns)):
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            errors.append(f"{label} er ikke en gyldig IPv4-adresse.")
    if not DOMAIN_RE.match(data.domain or ""):
        errors.append("Domæne skal være f.eks. 'lab.local'.")
    if "@" not in data.mailto:
        errors.append("Admin e-mail er ugyldig.")
    if data.filesystem not in ("ext4", "xfs", "zfs"):
        errors.append("Filsystem skal være ext4, xfs eller zfs.")
    if data.keyboard not in KEYBOARDS:
        errors.append(f"Ukendt tastaturlayout '{data.keyboard}'.")
    if not re.fullmatch(r"[a-z]{2}", data.country or ""):
        errors.append("Land skal være en 2-bogstavs kode, f.eks. 'dk'.")
    if not re.fullmatch(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", data.timezone or ""):
        errors.append("Tidszone skal være f.eks. 'Europe/Copenhagen'.")

    hostnames, ips = set(), set()
    for node in data.nodes:
        prev = previous.get(node.mac_address, {})
        disk_names = {d["name"] for d in prev.get("discovered_disks", [])}
        if not HOSTNAME_RE.match(node.hostname or ""):
            errors.append(f"{node.mac_address}: ugyldigt hostname '{node.hostname}' (kun a-z, 0-9 og '-').")
        if node.hostname in hostnames:
            errors.append(f"Hostname '{node.hostname}' er brugt flere gange.")
        hostnames.add(node.hostname)
        try:
            address = ipaddress.IPv4Address(node.ip)
            if address not in network or address in (network.network_address, network.broadcast_address):
                errors.append(f"{node.hostname}: IP {node.ip} skal ligge i PXE-netværket {network}.")
            if node.ip in (server_address, data.gateway):
                errors.append(f"{node.hostname}: IP {node.ip} er allerede brugt af automation-serveren/gateway.")
        except ValueError:
            errors.append(f"{node.hostname}: '{node.ip}' er ikke en gyldig IP.")
        if node.ip in ips:
            errors.append(f"IP {node.ip} er brugt flere gange.")
        ips.add(node.ip)
        if not disk_names:
            errors.append(f"{node.hostname}: discovery er ikke færdig for {node.mac_address}.")
        elif node.disk not in disk_names:
            errors.append(f"{node.hostname}: OS-disk '{node.disk}' blev ikke fundet ved discovery.")
        if node.enable_ceph:
            if not data.create_cluster:
                errors.append("Ceph kræver at 'Opret Cluster' er slået til.")
            if not node.ceph_disks:
                errors.append(f"{node.hostname}: vælg mindst én OSD-disk til Ceph.")
            if node.disk in node.ceph_disks:
                errors.append(f"{node.hostname}: OS-disken kan ikke også bruges som OSD-disk.")
            if len(set(node.ceph_disks)) != len(node.ceph_disks):
                errors.append(f"{node.hostname}: samme OSD-disk er valgt flere gange.")
            if disk_names and not set(node.ceph_disks) <= disk_names:
                errors.append(f"{node.hostname}: en OSD-disk blev ikke fundet ved discovery.")

    if data.create_cluster:
        if not re.fullmatch(r"[A-Za-z0-9-]{1,15}", data.cluster_name or ""):
            errors.append("Clusternavn må kun indeholde bogstaver, tal og '-' (max 15 tegn).")
        ceph_count = sum(1 for node in data.nodes if node.enable_ceph)
        if ceph_count:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", data.ceph_pool or ""):
                errors.append("Ugyldigt Ceph pool-navn.")
            if not 1 <= data.ceph_size <= ceph_count:
                errors.append(f"Replika size ({data.ceph_size}) skal være mellem 1 og antal Ceph-noder ({ceph_count}).")
            if not 1 <= data.ceph_min_size <= data.ceph_size:
                errors.append("Replika min_size skal være mellem 1 og size.")
    if errors:
        raise HTTPException(status_code=400, detail="\n".join(errors))


@app.post("/api/baremetal/report-disks/{mac}")
def report_node_disks(mac: str, disks: List[DisksInfo]):
    """Endpoint kaldet af discovery-image for kun godkendte MAC-adresser"""
    with session_lock:
        session = load_session()
        if not session:
            raise HTTPException(status_code=400, detail="Ingen aktiv PXE-session fundet")
        node = find_node(session, [mac])
        if not node:
            raise HTTPException(status_code=403, detail="MAC-adresse ikke godkendt")
        node["discovered_disks"] = [d.model_dump() for d in disks]
        if node.get("status") not in INSTALLED_STATES:
            node["status"] = "discovered"
            node["status_message"] = f"{len(disks)} diske fundet - venter på installation"
        save_session(session)
    # Noden er tilbage i discovery - en tidligere afbrydelse er dermed håndteret.
    clear_aborted(mac)
    return {"status": "success", "message": "Diske opdateret"}


@app.get("/api/baremetal/next-action/{mac}")
def next_action(mac: str):
    """Discovery-imaget poller her efter disk-rapporten. 'install' = gør OS-disken ikke-bootbar,
    sæt næste boot til PXE og genstart ind i Proxmox installeren."""
    with session_lock:
        session = load_session()
        node = find_node(session, [mac]) if session else None
        if not node:
            # Portalen er nulstillet (eller noden er fjernet): vent på en ny discovery.
            return {"action": "reset"}
        if session.get("mode") == "discovery" and not node.get("discovered_disks"):
            # Ny discovery efter nulstilling: noden kører stadig discovery-imaget og rapporterer igen.
            return {"action": "report"}
        if session.get("mode") == "install" and session.get("phase") == "installing" and node.get("status") in ("waiting_install", "install_requested"):
            node["status"] = "install_requested"
            node["status_message"] = "Genstarter til netværksboot (PXE)"
            save_session(session)
            return {"action": "install", "disk": node.get("disk", "")}
    return {"action": "wait"}


@app.get("/api/baremetal/nodes")
def get_current_nodes():
    session = load_session()
    if not session:
        return {"nodes": []}
    return {
        "nodes": session.get("nodes", []),
        "mode": session.get("mode"),
        "phase": session.get("phase"),
        "phase_message": session.get("phase_message", ""),
        "pxe_running": session.get("pxe_running", False),
        "create_cluster": session.get("create_cluster", False),
        "cluster": session.get("cluster", {}),
    }


@app.post("/api/baremetal/start")
def start_baremetal_provisioning(data: Step1Data):
    global dnsmasq_process, prepare_thread
    try:
        data.interface = resolve_pxe_interface(data.interface)
        is_discovery = data.selected_iso == "discovery.iso"
        missing_boot_files = [name for name in ("ipxe.efi", "undionly.kpxe") if not (TFTP_DIR / name).exists()]
        if missing_boot_files:
            raise HTTPException(status_code=400, detail=f"PXE-bootfiler mangler i {TFTP_DIR}: {', '.join(missing_boot_files)}. Kør install.sh igen.")
        if is_discovery:
            if not all((DISCOVERY_DIR / name).exists() for name in ("vmlinuz", "initrd", DISCOVERY_ISO_NAME)):
                raise HTTPException(status_code=400, detail="Discovery-image mangler: upload Ubuntu Server ISO'en på setup-siden.")
            kernel_description = subprocess.run(
                ["file", str(DISCOVERY_DIR / "vmlinuz")], capture_output=True, text=True, check=False
            ).stdout.lower()
            if not any(architecture in kernel_description for architecture in ("x86-64", "x86_64", "amd64")):
                raise HTTPException(status_code=400, detail="Discovery-image er ikke amd64/x86-64. Brug en Ubuntu Server amd64 ISO.")
        else:
            iso_path = PROXMOX_ISO_DIR / Path(data.selected_iso).name
            if not iso_path.exists():
                raise HTTPException(status_code=404, detail=f"ISO filen {data.selected_iso} blev ikke fundet.")
            if prepare_thread and prepare_thread.is_alive():
                raise HTTPException(status_code=409, detail="Proxmox installeren er allerede ved at blive forberedt - vent lidt.")

        server_address, netmask, pool_start, pool_end, prefix_len = detect_interface_network(data.interface, len(data.nodes))

        for node in data.nodes:
            node.mac_address = normalize_mac(node.mac_address)
        previous_session = load_session() or {}
        previous = {n["mac_address"]: n for n in previous_session.get("nodes", [])}
        retry_install = not is_discovery and previous_session.get("mode") == "install"

        if retry_install and not install_failed(previous_session) and not all(
            n.get("status") in INSTALLED_STATES for n in previous_session.get("nodes", [])
        ):
            raise HTTPException(status_code=409, detail="Installationen kører allerede. Den kan kun startes igen hvis en node fejler.")

        if not is_discovery:
            validate_install(data, server_address, prefix_len, previous)

        conf_lines = [
            # Bliv root, så TFTP kan læse filer under f.eks. /home/<bruger> (mode 0750).
            "user=root",
            f"interface={data.interface}",
            "bind-interfaces",
            f"dhcp-range={pool_start},{pool_end},{netmask},1h",
            "dhcp-ignore=tag:!known",
        ]
        if data.gateway:
            conf_lines.append(f"dhcp-option=option:router,{data.gateway}")
        if data.dns:
            conf_lines.append(f"dhcp-option=option:dns-server,{data.dns}")
        conf_lines.append("")

        session_nodes = []
        for index, node in enumerate(data.nodes):
            prev = previous.get(node.mac_address, {})
            if is_discovery:
                node.ip = str(ipaddress.IPv4Address(int(ipaddress.IPv4Address(pool_start)) + index))
            node_dict = node.model_dump()
            # Behold diske fundet ved discovery - frontend sender dem ikke med.
            node_dict["discovered_disks"] = prev.get("discovered_disks") or node_dict["discovered_disks"]
            if is_discovery:
                node_dict["status"] = "discovered" if node_dict["discovered_disks"] else "waiting_discovery"
                node_dict["status_message"] = "Diske fundet" if node_dict["discovered_disks"] else "Afventer discovery"
            elif retry_install and prev.get("status") in INSTALLED_STATES:
                # Nyt forsøg efter fejl: allerede installerede noder røres ikke.
                node_dict = prev
            else:
                node_dict["status"] = "waiting_install"
                node_dict["status_message"] = "Afventer start af installation"
            session_nodes.append(node_dict)
            conf_lines.append(f"dhcp-host={node.mac_address},{node.hostname},{node.ip},set:known")

        conf_lines.extend([
            "",
            "enable-tftp",
            f"tftp-root={TFTP_DIR}",
            # Undgå boot-loop: klienter der allerede kører iPXE (identificeret via DHCP user-class)
            # henter scriptet direkte over lokal HTTP og prøver derfor ikke net0 igen.
            "dhcp-userclass=set:ipxe,iPXE",
            # Option 93 (client-arch): 7/9 = UEFI x86-64, alt andet behandles som legacy BIOS.
            "dhcp-match=set:efi64,option:client-arch,7",
            "dhcp-match=set:efi64,option:client-arch,9",
            f"dhcp-boot=tag:ipxe,http://{server_address}:8000/auto-installer.ipxe",
            "dhcp-boot=tag:!ipxe,tag:efi64,ipxe.efi",
            "dhcp-boot=tag:!ipxe,tag:!efi64,undionly.kpxe"
        ])

        version_name = "discovery" if is_discovery else Path(data.selected_iso).stem
        session_data = data.model_dump(exclude={"root_password", "nodes"})
        session_data.update({
            "nodes": session_nodes,
            "network_prefix_length": prefix_len,
            "server_address": server_address,
            "mode": "discovery" if is_discovery else "install",
            "version": version_name,
            "phase": "discovery" if is_discovery else "preparing",
            "phase_message": "Discovery kører" if is_discovery else "Forbereder Proxmox installer (ca. 2 min første gang)...",
            "pxe_running": True,
            "cluster": {"status": "pending" if data.create_cluster else "disabled", "message": "", "log": []},
        })

        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        with session_lock:
            if (load_session() or {}).get("terraform"):
                raise HTTPException(status_code=409, detail="En Terraform-session findes allerede. Tilføj/fjern services i Step 2, eller brug 'Slet konfiguration og start forfra' før en ny installation.")
            save_session(session_data)
        if not is_discovery:
            save_password(data.root_password)

        if dnsmasq_process and dnsmasq_process.poll() is None:
            dnsmasq_process.terminate()
            dnsmasq_process.wait(timeout=10)

        with open(SESSION_DIR / "dnsmasq.conf", "w") as f:
            f.write("\n".join(conf_lines))

        # Log til fil i stedet for en pipe, der aldrig læses (fyldt pipe = dnsmasq hænger).
        dnsmasq_log = open(SESSION_DIR / "dnsmasq.log", "ab")
        dnsmasq_process = subprocess.Popen(
            ["sudo", "dnsmasq", "-C", str(SESSION_DIR / "dnsmasq.conf"), "-d"],
            stdout=dnsmasq_log,
            stderr=subprocess.STDOUT
        )
        dnsmasq_log.close()

        if not is_discovery:
            answer_url = f"http://{server_address}:8000/api/baremetal/answer"
            prepare_thread = threading.Thread(target=run_prepare, args=(iso_path, version_name, answer_url, reset_generation), daemon=True)
            prepare_thread.start()
            return {"status": "success", "message": f"Proxmox installation startet for {len(data.nodes)} node(r). Installeren forberedes nu - noder i discovery genstarter automatisk, slukkede noder skal blot tændes."}

        return {"status": "success", "message": f"PXE/DHCP startet for {len(data.nodes)} node(r) med discovery."}

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/baremetal/reset")
def reset_baremetal():
    """Stop PXE/DHCP, afbryd igangværende installationer og slet al konfiguration, så man starter forfra med discovery."""
    global reset_generation
    if setup_assets.assets_busy() or (prepare_thread and prepare_thread.is_alive()):
        raise HTTPException(status_code=409, detail="En upload/download eller klargøring af installer kører - vent til den er færdig, og prøv igen.")
    with session_lock:
        if terraform.busy():
            raise HTTPException(status_code=409, detail="Terraform kører. Vent til kørslen er færdig, før du starter forfra.")
        stop_pxe()
        try:
            terraform.reset()
        except terraform_runner.TerraformError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        reset_generation += 1
        session = load_session()
        if session and session.get("mode") == "install":
            aborted = load_aborted()
            for node in session.get("nodes", []):
                if node.get("status") not in READY_STATES:
                    aborted[node["mac_address"]] = {"disk": node.get("disk", ""), "hostname": node.get("hostname", "")}
            save_aborted(aborted)
        for path in (SESSION_FILE, SECRETS_FILE, SESSION_DIR / "dnsmasq.conf", SESSION_DIR / "dnsmasq.log",
                     TERRAFORM_FILE, ANSIBLE_VARS_FILE):
            path.unlink(missing_ok=True)
        setup_assets.delete_all_assets()
    return {"status": "reset", "message": "Alt er slettet - start forfra med at uploade ISO-filerne."}


def load_aborted() -> dict:
    try:
        return json.loads(ABORTED_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_aborted(aborted: dict):
    ABORTED_FILE.write_text(json.dumps(aborted, indent=2))


def aborted_entry(macs) -> Optional[tuple[str, dict]]:
    aborted = load_aborted()
    return next(((m.lower(), aborted[m.lower()]) for m in macs if m and m.lower() in aborted), None)


def clear_aborted(mac: str):
    with session_lock:
        aborted = load_aborted()
        if aborted.pop(mac.lower(), None) is not None:
            save_aborted(aborted)


@app.get("/api/baremetal/abort-check/{mac}")
def abort_check(mac: str):
    """Kaldes først af first-boot scriptet: blev noden afbrudt af 'start forfra' mens den installerede?
    Afbrydelsen gælder indtil noden har rapporteret fra discovery igen (så ryddes den i report-disks)."""
    with session_lock:
        entry = aborted_entry([mac])
    return {"abort": True, "disk": entry[1].get("disk", "")} if entry else {"abort": False}


def install_failed(session: dict) -> bool:
    return session.get("phase") == "error" or any(n.get("status") == "error" for n in session.get("nodes", []))


def stop_pxe():
    global dnsmasq_process
    if dnsmasq_process and dnsmasq_process.poll() is None:
        dnsmasq_process.terminate()
        try:
            dnsmasq_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            dnsmasq_process.kill()
    dnsmasq_process = None


def maybe_stop_pxe():
    """Stop PXE/DHCP automatisk når alle noder er installeret - de bruger derefter statisk IP."""
    with session_lock:
        session = load_session()
        if not session or session.get("mode") != "install" or not session.get("pxe_running"):
            return
        if not all(n.get("status") in INSTALLED_STATES for n in session.get("nodes", [])):
            return
        session["pxe_running"] = False
        session["phase_message"] = "Alle noder er installeret - PXE/DHCP er stoppet automatisk."
        save_session(session)
    stop_pxe()


@app.get("/auto-installer.ipxe")
def get_ipxe_script(request: Request, mac: str = ""):
    host = request.headers.get("host", "").split(":")[0]
    if not host:
        raise HTTPException(status_code=400, detail="Mangler Host-header til iPXE-scriptet.")
    session = load_session()
    if not session:
        raise HTTPException(status_code=400, detail="Ingen aktiv PXE-session.")
    node = node_for_request(session, mac, request)

    if session.get("mode") == "discovery":
        # systemd.run kører uden shell, så pipe'en pakkes ind i bash -c. casper kræver boot=casper + url= til rootfs.
        ipxe_script = f"""#!ipxe

kernel http://{host}:8000/proxmox/discovery/vmlinuz initrd=initrd boot=casper ip=dhcp url=http://{host}:8000/proxmox/discovery/{DISCOVERY_ISO_NAME} cloud-config-url=/dev/null ds=nocloud portal.server=http://{host}:8000 systemd.run="/bin/bash -c 'curl -fsSL http://{host}:8000/proxmox/discovery/discovery-script.sh | bash'" quiet
initrd http://{host}:8000/proxmox/discovery/initrd
boot
"""
        return Response(content=ipxe_script, media_type="text/plain")

    # Allerede installeret, ukendt node, fejl - eller installeren har allerede hentet sin svarfil
    # (så webhook'en kan være gået tabt): boot lokal disk i stedet for at risikere geninstallation.
    if not node or node.get("status") not in INSTALLABLE_STATES or node.get("answer_served"):
        return Response(content="#!ipxe\necho Ingen installation til denne node - booter fra lokal disk\nsleep 3\nexit\n", media_type="text/plain")

    if session.get("phase") != "installing":
        retry_url = f"http://{host}:8000/auto-installer.ipxe?mac=${{netX/mac}}"
        return Response(
            content=f"#!ipxe\necho Venter paa at Proxmox installeren bliver klar...\nsleep 15\nchain {retry_url}\n",
            media_type="text/plain",
        )

    base = f"http://{host}:8000/proxmox/extracted/{session['version']}-auto"
    if node:
        update_node(node["mac_address"], status="installing", status_message="Henter Proxmox installer")
    ipxe_script = f"""#!ipxe

kernel {base}/vmlinuz initrd=initrd.img {INSTALLER_CMDLINE}
initrd {base}/initrd.img
initrd {base}/proxmox.iso proxmox.iso
boot
"""
    return Response(content=ipxe_script, media_type="text/plain")


def build_answer_toml(session: dict, node: dict, password: str) -> str:
    q = json.dumps  # JSON-strenge er gyldige TOML basic strings
    base_url = server_url(session)
    mac_compact = node["mac_address"].replace(":", "")
    disk_setup = f'filesystem = {q(session["filesystem"])}\ndisk-list = [{q(node["disk"])}]'
    if session["filesystem"] == "zfs":
        disk_setup += '\nzfs.raid = "raid0"'
    return f"""[global]
keyboard = {q(session["keyboard"])}
country = {q(session["country"])}
fqdn = {q(node["hostname"] + "." + session["domain"])}
mailto = {q(session["mailto"])}
timezone = {q(session["timezone"])}
root-password = {q(password)}

[network]
source = "from-answer"
cidr = {q(node["ip"] + "/" + str(session["network_prefix_length"]))}
gateway = {q(session["gateway"])}
dns = {q(session["dns"])}
filter.ID_NET_NAME_MAC = {q("*" + mac_compact)}

[disk-setup]
{disk_setup}

[post-installation-webhook]
url = {q(base_url + "/api/baremetal/installed")}

[first-boot]
source = "from-url"
ordering = "network-online"
url = {q(base_url + "/api/baremetal/first-boot.sh")}
"""


ABORT_ANSWER_TOML = """[global]
keyboard = "en-us"
country = "us"
fqdn = "aborted.invalid"
mailto = "root@aborted.invalid"
timezone = "UTC"
root-password = "aborted-by-portal-reset"
reboot-on-error = true

[network]
source = "from-dhcp"

[disk-setup]
filesystem = "ext4"
disk-list = ["portal-reset-no-such-disk"]
"""


@app.post("/api/baremetal/answer")
async def get_answer_toml(request: Request):
    """Kaldes af Proxmox' auto-installer (HTTP POST med system-info inkl. MAC-adresser)."""
    try:
        system_info = await request.json()
    except Exception:
        system_info = {}
    macs = [iface.get("mac", "") for iface in system_info.get("network_interfaces", []) if isinstance(iface, dict)]
    session = load_session()
    node = find_node(session, macs) if session and session.get("mode") == "install" else None
    if not node and aborted_entry(macs):
        # Afbrudt af "start forfra": svar der ikke kan installeres (disken findes ikke), så installeren
        # fejler FØR den skriver noget og genstarter selv (reboot-on-error) - videre til PXE/discovery.
        return Response(content=ABORT_ANSWER_TOML, media_type="text/plain")
    if not node:
        raise HTTPException(status_code=404, detail=f"Ingen node matcher MAC-adresserne {macs}")
    if node.get("status") not in INSTALLABLE_STATES:
        raise HTTPException(status_code=409, detail=f"{node['hostname']} skal ikke installeres (status: {node.get('status')}).")
    toml_content = build_answer_toml(session, node, load_password())
    update_node(node["mac_address"], status="installing", status_message="Installerer Proxmox...", answer_served=True)
    return Response(content=toml_content, media_type="text/plain")


@app.post("/api/baremetal/installed")
async def installation_finished(request: Request):
    """Proxmox' post-installation webhook."""
    payload = (await request.body()).decode(errors="replace").lower()
    session = load_session()
    # Kun under en installation - en afbrudt node må ikke markeres installeret i en ny discovery.
    node = find_node(session, set(MAC_RE.findall(payload))) if session and session.get("mode") == "install" else None
    if not node:
        raise HTTPException(status_code=404, detail="Ukendt node")
    update_node(node["mac_address"], status="installed", status_message="Proxmox installeret - første opstart")
    maybe_stop_pxe()
    return {"status": "ok"}


@app.get("/api/baremetal/first-boot.sh")
def first_boot_script(request: Request):
    # Skal også virke efter "start forfra" (ingen session), så afbrudte noder kan rydde op.
    session = load_session()
    portal_url = server_url(session) if session else f"http://{request.headers.get('host', '').split(':')[0]}:8000"
    script = (BASE_DIR / "backend" / "templates" / "first-boot.sh").read_text().replace("__PORTAL_URL__", portal_url)
    return Response(content=script, media_type="text/plain")


@app.get("/api/baremetal/first-boot-config/{mac}")
def first_boot_config(mac: str):
    session = load_session()
    node = find_node(session, [mac]) if session else None
    if not node:
        raise HTTPException(status_code=404, detail="Ukendt node")
    install_ceph = bool(session.get("create_cluster") and node.get("enable_ceph"))
    serial_by_name = {d.get("name"): d.get("serial") for d in node.get("discovered_disks", [])}
    # Ceph-diskene slettes ved første opstart, så rester fra et tidligere cluster ikke ligner OSD'er.
    wipe = [serial_by_name.get(name) for name in node.get("ceph_disks", []) if serial_by_name.get(name)] if install_ceph else []
    return {"install_ceph": install_ceph, "wipe_serials": wipe}


@app.post("/api/baremetal/first-boot-done/{mac}")
def first_boot_done(mac: str, result: FirstBootResult):
    session = load_session()
    if not session or session.get("mode") != "install" or aborted_entry([mac]):
        raise HTTPException(status_code=404, detail="Ukendt node")
    if result.ok:
        node = update_node(mac, status="ready", status_message=result.message or "Klar")
    else:
        node = update_node(mac, status="error", status_message=f"First-boot fejlede: {result.message}")
    if not node:
        raise HTTPException(status_code=404, detail="Ukendt node")
    maybe_start_cluster_build()
    return {"status": "ok"}


@app.post("/api/baremetal/cluster/retry")
def retry_cluster():
    session = load_session()
    if not session or not session.get("create_cluster"):
        raise HTTPException(status_code=400, detail="Ingen cluster-opsætning i denne session.")
    if not all(node.get("status") in READY_STATES for node in session["nodes"]):
        raise HTTPException(status_code=400, detail="Alle noder skal være installeret og klar før cluster kan oprettes.")
    maybe_start_cluster_build(force=True)
    return {"status": "started", "message": "Cluster-opsætning startet igen."}


# --- Step 2: VM-template (golden image) ---
def template_readiness(session: Optional[dict]) -> tuple[bool, str]:
    if not session or session.get("mode") != "install":
        return False, "Installér Proxmox-noderne i Step 1 først."
    if not all(n.get("status") in READY_STATES for n in session.get("nodes", [])):
        return False, "Venter på at alle noder er installeret og klar."
    if session.get("create_cluster") and session.get("cluster", {}).get("status") != "done":
        return False, "Venter på at cluster/Ceph-opsætningen er færdig."
    if not load_password():
        return False, "Root password mangler - start installationen fra Step 1."
    version = setup_assets.ubuntu_version()
    image = setup_assets.cloudimg_path(version)
    if not image or not image.exists():
        return False, "Ubuntu cloud image er ikke hentet endnu - se 'Setup / ISO-filer'."
    return True, ""


def run_template_build(session: dict, password: str, version: str, generation: int):
    image = setup_assets.cloudimg_path(version)
    try:
        result = template_builder.build_template(
            session, password, image.name, f"{server_url(session)}/proxmox/cloudimg/{image.name}",
            setup_assets.cloudimg_sha256(image), version, log=lambda m: update_template(generation, message=m, log=m),
        )
        update_template(generation, status="done", **result, message=f"Template '{result['name']}' er klar.")
    except SessionReset:
        pass
    except Exception as error:
        try:
            update_template(generation, status="error", message=f"Fejl: {error}", log=f"Fejl: {error}")
        except SessionReset:
            pass


@app.get("/api/template/status")
def template_status():
    session = load_session()
    ready, reason = template_readiness(session)
    version = setup_assets.ubuntu_version()
    nodes = (session or {}).get("nodes") or []
    template = (session or {}).get("template", {})
    if template.get("status") == "done" and not template.get("storage"):
        node = next((n for n in nodes if n["hostname"] == template.get("node")), None)
        if not node or not template.get("vmid") or not load_password():
            raise HTTPException(status_code=502, detail="Kan ikke finde placeringen for den eksisterende template.")
        try:
            api = proxmox_cluster.ProxmoxAPI(node["ip"], load_password())
            api.login()
            storage = template_builder.template_disk_storage(api, node["hostname"], template["vmid"])
        except proxmox_cluster.ProxmoxError as error:
            raise HTTPException(status_code=502, detail=str(error)) from error
        template = {**template, "storage": storage}
    plan = {
        "name": template_builder.template_name(version) if version else "",
        "vmid": template_builder.PREFERRED_VMID,
        "node": nodes[0]["hostname"] if nodes else "",
        "storage": (session or {}).get("ceph_pool") if (session or {}).get("create_cluster") else "local-lvm",
        "bridge": "vmbr0",
        "version": version,
    }
    return {"ready": ready, "reason": reason, "plan": plan, "template": template}


@app.get("/api/template/locations")
def template_locations():
    session = load_session()
    ready, reason = template_readiness(session)
    if not ready:
        raise HTTPException(status_code=400, detail=reason)
    try:
        return {"locations": template_builder.template_locations(session, load_password())}
    except proxmox_cluster.ProxmoxError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


class TemplateTarget(BaseModel):
    node: str
    storage: str


@app.post("/api/template/build")
def start_template_build(target: Optional[TemplateTarget] = None):
    global template_thread
    with session_lock:
        session = load_session()
        ready, reason = template_readiness(session)
        if not ready:
            raise HTTPException(status_code=400, detail=reason)
        if template_thread and template_thread.is_alive():
            raise HTTPException(status_code=409, detail="Templaten er allerede ved at blive bygget.")
        if session.get("template", {}).get("status") == "done":
            raise HTTPException(status_code=409, detail="Templaten findes allerede - placeringen kan ikke ændres.")
        node = next((n for n in session["nodes"] if n["hostname"] == target.node), None) if target else session["nodes"][0]
        if not node:
            raise HTTPException(status_code=400, detail="Den valgte node findes ikke i denne installation.")
        selected = {"node": node["hostname"]}
        if target:
            if not target.storage:
                raise HTTPException(status_code=400, detail="Vælg storage til templaten.")
            selected["storage"] = target.storage
        session["template"] = selected
        try:
            api = proxmox_cluster.ProxmoxAPI(node["ip"], load_password())
            api.login()
            storage = template_builder.choose_storage(api, node["hostname"], session)
        except proxmox_cluster.ProxmoxError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        session["template"] = {**selected, "storage": storage, "status": "running", "message": "Starter...", "log": []}
        save_session(session)
        generation = reset_generation
        template_thread = threading.Thread(
            target=run_template_build, args=(session, load_password(), setup_assets.ubuntu_version(), generation),
            daemon=True
        )
        template_thread.start()
    return {"status": "started"}


# --- Step 2: Terraform preview, plan og godkendelse ---
terraform = terraform_runner.TerraformManager(
    BASE_DIR, load_session, save_session, load_password, session_lock,
)


@app.get("/api/terraform/options")
def terraform_options():
    try:
        return terraform_runner.discover_options(load_session(), load_password())
    except (terraform_runner.TerraformError, proxmox_cluster.ProxmoxError, ValueError, KeyError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/terraform/status")
def terraform_status():
    return terraform.status()


@app.post("/api/generate")
def generate_config(data: terraform_runner.ConfigurationInput):
    try:
        return terraform.generate(data)
    except terraform_runner.DuplicateVMName as error:
        raise HTTPException(status_code=409, detail={"code": "duplicate_vm_name", "name": error.name,
                                                     "message": str(error)}) from error
    except (terraform_runner.TerraformError, proxmox_cluster.ProxmoxError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/terraform/apply")
def apply_terraform(data: terraform_runner.ApprovalInput):
    try:
        terraform.approve(data)
    except terraform_runner.DuplicateVMName as error:
        raise HTTPException(status_code=409, detail={"code": "duplicate_vm_name", "name": error.name,
                                                     "message": str(error)}) from error
    except (terraform_runner.TerraformError, proxmox_cluster.ProxmoxError, OSError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "applying"}
