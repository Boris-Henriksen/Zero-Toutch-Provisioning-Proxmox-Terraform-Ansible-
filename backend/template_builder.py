"""Bygger en Ubuntu cloud-init VM-template (golden image) på clusteret via Proxmox' REST API.

Templaten er bevidst minimal: kun cloud image + cloud-init-drev. Bruger, SSH-nøgler, IP, CPU,
RAM og diskstørrelse sættes pr. VM af Terraform, når der klones i Step 2.
"""
from typing import Callable

from proxmox_cluster import ProxmoxAPI, ProxmoxError, wait_for_pgs_active

PREFERRED_VMID = 9000
IMPORT_STORAGE = "local"
PORTAL_MARKER = "oprettet af Infrastruktur Portal"


def template_name(version: str) -> str:
    return f"ubuntu-{version}-cloudinit"


def template_disk_storage(api: ProxmoxAPI, node: str, vmid: int) -> str:
    config = api.get(f"/nodes/{node}/qemu/{vmid}/config") or {}
    disk = config.get("scsi0", "")
    if ":" not in disk:
        raise ProxmoxError(f"Kan ikke finde template-diskens storage for VM {vmid}")
    return disk.split(":", 1)[0]


def image_storages(api: ProxmoxAPI, node: str) -> list:
    return [s for s in (api.get(f"/nodes/{node}/storage", {"content": "images"}) or [])
            if s.get("active") and s.get("enabled", 1) and s.get("storage")]


def template_locations(session: dict, password: str) -> list:
    locations = []
    for node in session["nodes"]:
        api = ProxmoxAPI(node["ip"], password)
        api.login()
        for storage in image_storages(api, node["hostname"]):
            locations.append({"node": node["hostname"], "storage": storage["storage"],
                              "shared": bool(storage.get("shared"))})
    return locations


def choose_storage(api: ProxmoxAPI, node: str, session: dict) -> str:
    """Ceph-poolen fra Step 1 (delt, så kloner kan køre på alle noder) - ellers local-lvm."""
    available = {s["storage"] for s in image_storages(api, node)}
    selected = session.get("template", {}).get("storage")
    if selected:
        if selected not in available:
            raise ProxmoxError(f"Storage '{selected}' er ikke aktiv til VM-diske på {node}")
        return selected
    preferred = session.get("ceph_pool") if session.get("create_cluster") else None
    for candidate in (preferred, "local-lvm"):
        if candidate and candidate in available:
            return candidate
    if available:
        return sorted(available)[0]
    raise ProxmoxError(f"Ingen aktiv storage til VM-diske på {node}")


def choose_bridge(api: ProxmoxAPI, node: str) -> str:
    bridges = sorted(i.get("iface") for i in (api.get(f"/nodes/{node}/network", {"type": "any_bridge"}) or []))
    if "vmbr0" in bridges or not bridges:
        return "vmbr0"
    return bridges[0]


def ensure_import_content(api: ProxmoxAPI, log: Callable[[str], None]):
    config = api.get(f"/storage/{IMPORT_STORAGE}") or {}
    content = {c for c in (config.get("content") or "").split(",") if c}
    if "import" not in content:
        log(f"Slår 'import' til på storage '{IMPORT_STORAGE}'...")
        api.put(f"/storage/{IMPORT_STORAGE}", {"content": ",".join(sorted(content | {"import"}))})


def remove_unfinished_vm(api: ProxmoxAPI, vm: dict, log: Callable[[str], None]):
    """En halvfærdig template fra et tidligere fejlet forsøg slettes - men kun hvis portalen selv har oprettet den."""
    vmid, node = vm["vmid"], vm.get("node")
    config = api.get(f"/nodes/{node}/qemu/{vmid}/config") or {}
    if PORTAL_MARKER not in (config.get("description") or ""):
        raise ProxmoxError(f"VM {vmid} hedder '{vm.get('name')}' men er ikke en template - slet den i Proxmox og prøv igen.")
    log(f"Sletter halvfærdig VM {vmid} fra et tidligere forsøg...")
    api.wait_task(node, api.delete(f"/nodes/{node}/qemu/{vmid}", {"purge": 1, "destroy-unreferenced-disks": 1}))


def build_template(session: dict, password: str, image_name: str, image_url: str, sha256: str,
                   version: str, log: Callable[[str], None]) -> dict:
    selected_node = session.get("template", {}).get("node")
    node = next((n for n in session["nodes"] if n["hostname"] == selected_node), None)
    if selected_node and not node:
        raise ProxmoxError(f"Ukendt template-node: {selected_node}")
    node = node or session["nodes"][0]
    node_name = node["hostname"]
    name = template_name(version)

    api = ProxmoxAPI(node["ip"], password)
    api.login()

    vms = api.get("/cluster/resources", {"type": "vm"}) or []
    existing = next((vm for vm in vms if vm.get("name") == name), None)
    if existing and existing.get("template"):
        log(f"Template '{name}' findes allerede (VM {existing['vmid']}).")
        existing_node = existing.get("node", node_name)
        return {"name": name, "vmid": existing["vmid"], "node": existing_node,
                "storage": template_disk_storage(api, existing_node, existing["vmid"])}
    if existing:
        remove_unfinished_vm(api, existing, log)
        vms = [vm for vm in vms if vm.get("vmid") != existing["vmid"]]

    storage = choose_storage(api, node_name, session)
    bridge = choose_bridge(api, node_name)
    if storage == session.get("ceph_pool"):
        wait_for_pgs_active(api, node_name, storage, log, timeout=120)

    # Proxmox' import-storage kræver endelsen .qcow2 (Ubuntus .img er qcow2-format).
    import_file = image_name.rsplit(".", 1)[0] + ".qcow2"
    volid = f"{IMPORT_STORAGE}:import/{import_file}"
    ensure_import_content(api, log)
    content = api.get(f"/nodes/{node_name}/storage/{IMPORT_STORAGE}/content", {"content": "import"}) or []
    if not any(c.get("volid") == volid for c in content):
        log(f"Henter cloud image til {node_name} fra portalen...")
        params = {"content": "import", "filename": import_file, "url": image_url}
        if sha256:
            params.update({"checksum": sha256, "checksum-algorithm": "sha256"})
        api.wait_task(node_name, api.post(f"/nodes/{node_name}/storage/{IMPORT_STORAGE}/download-url", params))

    used = {vm.get("vmid") for vm in vms}
    vmid = PREFERRED_VMID if PREFERRED_VMID not in used else int(api.get("/cluster/nextid"))

    log(f"Opretter VM {vmid} '{name}' på {node_name} (netværk {bridge})...")
    api.wait_task(node_name, api.post(f"/nodes/{node_name}/qemu", {
        "vmid": vmid,
        "name": name,
        "description": f"Ubuntu {version} cloud image - {PORTAL_MARKER}",
        "ostype": "l26",
        "cores": 2,
        "memory": 2048,
        "cpu": "x86-64-v2-AES",
        "scsihw": "virtio-scsi-single",
        "net0": f"virtio,bridge={bridge}",
        "serial0": "socket",
        "vga": "serial0",
        "agent": "enabled=1",
    }))

    # Diskene tilføjes hver for sig: i én samlet opgave holder importen storage-låsen så længe,
    # at oprettelsen af cloud-init-drevet timer ud ("storage-...-locked command timed out").
    config = f"/nodes/{node_name}/qemu/{vmid}/config"
    try:
        log(f"Importerer cloud image som disk på {storage} (kan tage nogle minutter)...")
        api.wait_task(node_name, api.post(config, {"scsi0": f"{storage}:0,import-from={volid},discard=on"}))
        log("Tilføjer cloud-init-drev...")
        api.wait_task(node_name, api.post(config, {"ide2": f"{storage}:cloudinit"}))
        api.wait_task(node_name, api.post(config, {"boot": "order=scsi0"}))
        log(f"Konverterer VM {vmid} til template...")
        api.wait_task(node_name, api.post(f"/nodes/{node_name}/qemu/{vmid}/template"))
    except ProxmoxError:
        # Ryd den halve VM op (inkl. diske), så et nyt forsøg starter rent.
        log(f"Rydder den halvfærdige VM {vmid} op...")
        try:
            api.wait_task(node_name, api.delete(f"/nodes/{node_name}/qemu/{vmid}",
                                                {"purge": 1, "destroy-unreferenced-disks": 1}))
        except ProxmoxError as cleanup_error:
            log(f"Oprydning fejlede - slet VM {vmid} manuelt i Proxmox: {cleanup_error}")
        raise
    log(f"Template '{name}' er klar (VM {vmid}).")
    return {"name": name, "vmid": vmid, "node": node_name, "storage": storage}

