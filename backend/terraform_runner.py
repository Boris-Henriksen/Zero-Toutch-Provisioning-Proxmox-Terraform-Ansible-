"""Genererer og udfører kun portalens Terraform-kode; den gemte plan skal godkendes."""
import base64
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import queue
import re
import signal
import shutil
import subprocess
import threading
import time
import uuid

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import BaseModel, Field

from proxmox_cluster import ProxmoxAPI, ProxmoxError
from template_builder import image_storages

PROVIDER_VERSION = "0.122.0"
BUSY_STATES = {"planning", "applying"}
SERVICE_KEY = r"^[a-z][a-z0-9_-]{0,62}$"
TERRAFORM_TIMEOUT = 1800
# Proxmox serialiserer diskoprettelse på delt storage (Ceph) med én cluster-lås; for mange
# samtidige kloner giver "cfs-lock ... got lock request timeout".
MAX_PARALLEL_CHANGES = 4


class TerraformError(Exception):
    pass


class DuplicateVMName(TerraformError):
    def __init__(self, name):
        self.name = name
        super().__init__(f"VM-navnet '{name}' er allerede i brug. Vælg et andet navn.")


class ServiceInput(BaseModel):
    key: str = Field(pattern=SERVICE_KEY)
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,62}$")
    node: str
    storage: str
    bridge: str
    cores: int = Field(ge=1, le=128)
    memory: int = Field(ge=256, le=1048576)
    disk: int = Field(ge=1, le=1048576)
    ip: str = ""


class ConfigurationInput(BaseModel):
    start_ip: str
    ssh_keys: list[str] = Field(default_factory=list)
    portal_ssh_key: bool = False
    parallel: bool = False
    username: str = Field(default="ubuntu", pattern=r"^[a-z_][a-z0-9_-]{0,30}$")
    vms: list[ServiceInput] = Field(max_length=100)


class ApprovalInput(BaseModel):
    revision: str
    confirm_deletions: bool = False


def hcl_string(value):
    return json.dumps(value, ensure_ascii=True).replace("${", "$${").replace("%{", "%%{")


def network_settings(session):
    nodes = session["nodes"]
    network = ipaddress.IPv4Interface(
        f"{nodes[0]['ip']}/{session['network_prefix_length']}"
    ).network
    gateway = ipaddress.IPv4Address(session["gateway"])
    if gateway not in network:
        raise TerraformError("Gateway fra Step 1 ligger ikke i nodernes subnet.")
    reserved = {str(network.network_address), str(network.broadcast_address), str(gateway)}
    reserved.update(n["ip"] for n in nodes)
    reserved.add(session["server_address"])
    dns = [str(ipaddress.IPv4Address(ip)) for ip in re.split(r"[\s,;]+", session["dns"].strip()) if ip]
    reserved.update(ip for ip in dns if ipaddress.IPv4Address(ip) in network)
    first = next((str(ip) for ip in network.hosts() if str(ip) not in reserved), None)
    if not first:
        raise TerraformError("Ingen ledige IP-adresser i subnettet.")
    return {"cidr": str(network), "prefix_length": network.prefixlen, "gateway": str(gateway),
            "dns": dns, "domain": session["domain"], "start_ip": first}, reserved


def discover_options(session, password):
    if not session or session.get("template", {}).get("status") != "done":
        raise TerraformError("Byg en færdig VM-template i Step 2 først.")
    if session.get("create_cluster") and session.get("cluster", {}).get("status") != "done":
        raise TerraformError("Vent til cluster-/Ceph-opsætningen er færdig.")
    built = session["template"]
    source = next((n for n in session["nodes"] if n["hostname"] == built["node"]), None)
    if not source:
        raise TerraformError("Templatens node findes ikke i denne installation.")
    network, _ = network_settings(session)
    nodes = []
    for node in session["nodes"] if session.get("create_cluster") else [source]:
        api = ProxmoxAPI(node["ip"], password)
        api.login()
        storages = image_storages(api, node["hostname"])
        bridges = api.get(f"/nodes/{node['hostname']}/network", {"type": "any_bridge"}) or []
        nodes.append({"name": node["hostname"], "ip": node["ip"],
                      "storages": [{"name": s["storage"], "shared": bool(s.get("shared"))} for s in storages],
                      "bridges": sorted(b["iface"] for b in bridges if b.get("iface"))})
    api = ProxmoxAPI(source["ip"], password)
    api.login()
    config = api.get(f"/nodes/{source['hostname']}/qemu/{built['vmid']}/config") or {}
    if not config.get("template"):
        raise TerraformError(f"VM {built['vmid']} er ikke længere en template.")
    disk = config.get("scsi0", "")
    size = re.search(r"(?:^|,)size=(\d+(?:\.\d+)?)([KMGT]?)", disk)
    if not size or ":" not in disk:
        raise TerraformError("Kan ikke læse størrelse/storage for templatens scsi0-disk.")
    minimum = math.ceil(float(size[1]) * {"": 1 / 1024**3, "K": 1 / 1024**2,
                                        "M": 1 / 1024, "G": 1, "T": 1024}[size[2]])
    endpoint = session["nodes"][0]["ip"] if session.get("create_cluster") else source["ip"]
    return {"nodes": nodes, "network": network, "api_ip": endpoint,
            "template": {**{k: built[k] for k in ("name", "vmid", "node")},
                         "storage": disk.split(":", 1)[0], "minimum_disk": minimum}}


def prepare_services(data, session, options, portal_public_key=""):
    network = ipaddress.IPv4Network(options["network"]["cidr"])
    _, reserved = network_settings(session)
    start = ipaddress.IPv4Address(data.start_ip)
    if start not in network:
        raise TerraformError("Start-IP ligger ikke i subnettet fra Step 1.")
    keys, names, services, used = set(), set(), [], set(reserved)
    previous = session.get("terraform", {}).get("addresses", {})
    for vm in data.vms:
        if vm.key in keys:
            raise TerraformError("Service-id skal være unikt.")
        if vm.name.lower() in names:
            raise DuplicateVMName(vm.name)
        keys.add(vm.key)
        names.add(vm.name.lower())
        node = next((n for n in options["nodes"] if n["name"] == vm.node), None)
        if not node or vm.storage not in {s["name"] for s in node["storages"]}:
            raise TerraformError(f"{vm.name}: den valgte node/storage er ikke aktiv.")
        if vm.bridge not in node["bridges"]:
            raise TerraformError(f"{vm.name}: netværksbroen findes ikke på {vm.node}.")
        if vm.disk < options["template"]["minimum_disk"]:
            raise TerraformError(f"{vm.name}: disk skal være mindst {options['template']['minimum_disk']} GB.")
        service = vm.model_dump()
        service["ip"] = vm.ip or previous.get(vm.key, "")
        if service["ip"]:
            address = ipaddress.IPv4Address(service["ip"])
            historical = {ip for key, ip in previous.items() if key != vm.key}
            if address not in network or str(address) in used or str(address) in historical:
                raise TerraformError(f"{vm.name}: IP {address} er reserveret, gentaget eller uden for subnettet.")
            service["ip"] = str(address)
            used.add(str(address))
        services.append(service)
    allocation_used = used | set(previous.values())
    for service in services:
        if service["ip"]:
            continue
        while str(start) in allocation_used and start in network:
            start += 1
        if start not in network:
            raise TerraformError("Der er ikke nok ledige IP-adresser efter Start-IP.")
        service["ip"] = str(start)
        used.add(str(start))
        allocation_used.add(str(start))
        start += 1
    ssh_keys = []
    supplied_keys = list(data.ssh_keys)
    if services and data.portal_ssh_key:
        if not portal_public_key:
            raise TerraformError("Portalserverens offentlige SSH-nøgle mangler.")
        supplied_keys.append(portal_public_key)
    if services and not supplied_keys:
        raise TerraformError("Aktivér portalserverens SSH-nøgle eller angiv mindst én offentlig SSH-nøgle.")
    for key in supplied_keys:
        parts = key.strip().split()
        if len(parts) < 2 or not re.fullmatch(r"(ssh-|ecdsa-|sk-)[A-Za-z0-9@._+-]+", parts[0]):
            raise TerraformError("Indsæt gyldige offentlige SSH-nøgler, én pr. linje.")
        try:
            if len(base64.b64decode(parts[1], validate=True)) < 16:
                raise ValueError()
        except ValueError:
            raise TerraformError("En offentlig SSH-nøgle har ugyldigt base64-indhold.") from None
        ssh_keys.append(" ".join(parts))
    return services, ssh_keys


def render_files(data, session, options, templates, portal_public_key=""):
    services, ssh_keys = prepare_services(data, session, options, portal_public_key)
    env = Environment(loader=FileSystemLoader(templates), undefined=StrictUndefined)
    env.filters["hcl"] = hcl_string
    context = {"provider_version": PROVIDER_VERSION, "api_ip": options["api_ip"],
               "template": options["template"], "network": options["network"],
               "username": data.username, "ssh_keys": ssh_keys, "vms": services}
    files = {"main.tf": env.get_template("cluster.tf.j2").render(**context)}
    for service in services:
        files[f"vm-{service['name']}.tf"] = env.get_template("vm.tf.j2").render(vm=service, **context)
    return files, services


def remove_orphan_cloudinit_drives(session, password, vms, log):
    """Sletter cloud-init-drev uden VM på de storages, planen bruger.

    En klon der fejler (f.eks. på en storage-lås) kan efterlade vm-<id>-cloudinit. Proxmox
    genbruger derefter VM-id'et, og næste klon fejler med "rbd create ... File exists".
    Drevet genereres altid af Proxmox, så kun disse slettes - aldrig datadiske.
    """
    ips = {node["hostname"]: node["ip"] for node in session["nodes"]}
    apis, checked, removed = {}, set(), []
    for vm in vms:
        node, storage = vm["node"], vm["storage"]
        if (node, storage) in checked or node not in ips:
            continue
        checked.add((node, storage))
        if node not in apis:
            apis[node] = ProxmoxAPI(ips[node], password)
            apis[node].login()
        api = apis[node]
        existing = {int(r["vmid"]) for r in api.get("/cluster/resources", {"type": "vm"}) or []}
        for volume in api.get(f"/nodes/{node}/storage/{storage}/content", {"content": "images"}) or []:
            match = re.search(r":(?:.*/)?vm-(\d+)-cloudinit(?:\.\w+)?$", volume.get("volid", ""))
            if not match or int(match[1]) in existing or volume["volid"] in removed:
                continue
            log(f"Sletter efterladt cloud-init-drev uden VM: {volume['volid']}")
            task = api.delete(f"/nodes/{node}/storage/{storage}/content/{volume['volid']}")
            if isinstance(task, str) and task.startswith("UPID:"):
                api.wait_task(node, task)
            removed.append(volume["volid"])
    return removed


def summarize_plan(plan):
    changes = []
    for resource in plan.get("resource_changes", []):
        change = resource["change"]
        actions = change["actions"]
        if actions == ["no-op"] or resource.get("mode") == "data":
            continue
        if resource.get("type") != "proxmox_virtual_environment_vm":
            raise TerraformError("Planen indeholder andre ressourcer end portalens VM'er.")
        values = change.get("after") or change.get("before") or {}
        changes.append({"address": resource["address"], "name": values.get("name", resource["address"]),
                        "node": values.get("node_name", ""), "actions": actions})
    return changes


class TerraformManager:
    def __init__(self, base, load_session, save_session, load_password, lock):
        self.root = Path(base) / "storage" / "terraform"
        self.templates = Path(base) / "backend" / "templates"
        self.load_session = load_session
        self.save_session = save_session
        self.load_password = load_password
        self.lock = lock
        self.thread = None

    def busy(self):
        return bool(self.thread and self.thread.is_alive())

    def workspace(self, state):
        name = state.get("workspace", "")
        if not re.fullmatch(r"[a-f0-9]{32}", name):
            raise TerraformError("Ugyldig Terraform-arbejdsmappe.")
        return self.root / name

    def portal_public_key(self, create=True):
        directory = self.root / "ssh"
        private_key = directory / "id_ed25519"
        try:
            if not private_key.exists():
                if not create:
                    raise TerraformError("Portalserverens private SSH-nøgle mangler. Gendan den fra backup før en ny plan.")
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                directory.chmod(0o700)
                commands = [["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                             "-C", "portal-automation", "-f", str(private_key)]]
            else:
                directory.chmod(0o700)
                private_key.chmod(0o600)
                commands = []
            commands.append(["ssh-keygen", "-y", "-P", "", "-f", str(private_key)])
            for command in commands:
                result = subprocess.run(command, input="", capture_output=True, text=True, timeout=30)
                if result.returncode:
                    raise TerraformError(f"Kunne ikke klargøre portalserverens SSH-nøgle: {result.stderr.strip()}")
            private_key.chmod(0o600)
            return result.stdout.strip() + " portal-automation"
        except FileNotFoundError:
            raise TerraformError("ssh-keygen mangler på portalserveren. Installér pakken openssh-client.") from None
        except subprocess.TimeoutExpired:
            raise TerraformError("Klargøring af portalserverens SSH-nøgle tog over 30 sekunder.") from None
        except OSError as error:
            raise TerraformError(f"Kunne ikke læse/gemme portalserverens SSH-nøgle: {error}") from error

    def update(self, revision, **fields):
        with self.lock:
            session = self.load_session()
            if not session or session.get("terraform", {}).get("revision") != revision:
                raise TerraformError("Terraform-sessionen er ændret.")
            state = session["terraform"]
            if "log" in fields:
                state.setdefault("log", []).extend(fields.pop("log").splitlines())
                state["log"] = state["log"][-300:]
            state.update(fields)
            self.save_session(session)

    def status(self):
        with self.lock:
            state = (self.load_session() or {}).get("terraform", {})
            if state.get("status") in BUSY_STATES and not self.busy():
                self.update(state["revision"], status="error",
                            message="Backend blev genstartet under kørslen. Generér en ny plan; state er bevaret.")
                state = self.load_session()["terraform"]
            return {k: v for k, v in state.items() if k not in {"workspace", "plan_hash", "addresses"}}

    def managed_vm_ids(self, previous):
        if not previous.get("workspace"):
            return {}
        workspace = self.workspace(previous)
        if not (workspace / "terraform.tfstate").exists():
            return {}
        try:
            result = subprocess.run(["terraform", "show", "-json", "terraform.tfstate"], cwd=workspace,
                                    capture_output=True, text=True, timeout=30)
        except FileNotFoundError:
            raise TerraformError("Terraform mangler på portal-serveren.") from None
        except subprocess.TimeoutExpired:
            raise TerraformError("Kunne ikke læse Terraform-state inden for 30 sekunder.") from None
        if result.returncode:
            raise TerraformError("Kunne ikke læse Terraform-state til kontrol af VM-navne.")
        try:
            state = json.loads(result.stdout)
            resources = state.get("values", {}).get("root_module", {}).get("resources", [])
            return {r["name"]: (str(r["values"]["vm_id"]), r["values"].get("node_name"))
                    for r in resources if r.get("type") == "proxmox_virtual_environment_vm"
                    and r.get("mode") == "managed" and r.get("values", {}).get("vm_id") is not None}
        except (ValueError, KeyError, TypeError) as error:
            raise TerraformError("Terraform-state kunne ikke fortolkes til kontrol af VM-navne.") from error

    def validate_vm_names(self, data, session, password, previous):
        seen = set()
        for vm in data.vms:
            if vm.name.lower() in seen:
                raise DuplicateVMName(vm.name)
            seen.add(vm.name.lower())
        managed = self.managed_vm_ids(previous)
        nodes = session["nodes"][:1] if session.get("create_cluster") else session["nodes"]
        existing = []
        for node in nodes:
            api = ProxmoxAPI(node["ip"], password)
            api.login()
            resources = api.get("/cluster/resources", {"type": "vm"})
            if not isinstance(resources, list):
                raise TerraformError(f"Kunne ikke læse VM-navne fra {node['hostname']}.")
            existing.extend(resources)
        for vm in data.vms:
            own = managed.get(vm.key)
            for resource in existing:
                if (resource.get("name") or "").lower() != vm.name.lower():
                    continue
                own_resource = (own and resource.get("type") == "qemu"
                                and str(resource.get("vmid")) == own[0]
                                and (session.get("create_cluster") or resource.get("node") == own[1]))
                if not own_resource:
                    raise DuplicateVMName(vm.name)

    def generate(self, data):
        with self.lock:
            if self.busy():
                raise TerraformError("Terraform kører allerede - vent til kørslen er færdig.")
            session = self.load_session()
            password = self.load_password()
            if not password:
                raise TerraformError("Proxmox-login mangler. Gennemfør Step 1 først.")
            options = discover_options(session, password)
            previous = session.get("terraform", {})
            self.validate_vm_names(data, session, password, previous)
            portal_public_key = previous.get("portal_public_key", "")
            if data.portal_ssh_key and data.vms:
                portal_public_key = self.portal_public_key(create=not bool(portal_public_key))
            files, services = render_files(data, session, options, self.templates, portal_public_key)
            state = {"workspace": previous.get("workspace") or uuid.uuid4().hex,
                     "revision": uuid.uuid4().hex, "status": "planning", "message": "Forbereder Terraform-plan...",
                     "files": files, "vms": services, "username": data.username, "ssh_keys": data.ssh_keys,
                     "portal_public_key": portal_public_key,
                     "start_ip": data.start_ip, "log": [], "changes": [],
                     "input": {**data.model_dump(), "vms": services},
                     "addresses": {**previous.get("addresses", {}), **{v["key"]: v["ip"] for v in services}}}
            workspace = self.workspace(state)
            workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
            workspace.chmod(0o700)
            for path in workspace.glob("*.tf"):
                if path.name not in files:
                    path.unlink()
            for name, content in files.items():
                (workspace / name).write_text(content)
            session["terraform"] = state
            self.save_session(session)
            self.thread = threading.Thread(target=self.plan, args=(state, password), daemon=True)
            self.thread.start()
            return self.status()

    def verify_files(self, state):
        workspace = self.workspace(state)
        actual = {p.name: p.read_text() for p in workspace.iterdir()
                  if p.name.endswith((".tf", ".tf.json"))}
        if actual != state["files"]:
            raise TerraformError("Terraform-filerne er ændret siden preview. Generér en ny plan.")
        if state.get("input", {}).get("portal_ssh_key") and state["vms"]:
            if self.portal_public_key(create=False) != state["portal_public_key"]:
                raise TerraformError("Portalserverens SSH-nøgle er ændret siden preview. Generér en ny plan.")

    def command(self, state, password, *args, log_output=True):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("TF_CLI_ARGS", "TF_LOG", "PROXMOX_VE_", "TF_VAR_"))}
        env.update(PROXMOX_VE_USERNAME="root@pam", PROXMOX_VE_PASSWORD=password,
                   TF_IN_AUTOMATION="1", TF_INPUT="0")
        self.update(state["revision"], message=f"terraform {args[0]}...",
                    log=f"$ terraform {' '.join(args)}")
        if args[0] == "apply":
            return self.stream_apply(state, password, env, args)
        try:
            process = subprocess.Popen(
                ["terraform", *args], cwd=self.workspace(state), env=env, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            )
        except FileNotFoundError:
            raise TerraformError("Terraform mangler på portal-serveren. Kør scripts/install-terraform.sh som root.") from None
        try:
            output, diagnostics = process.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
            raise TerraformError(f"terraform {args[0]} tog over 30 minutter og blev stoppet.") from None
        output = output.replace(password, "[REDACTED]")
        diagnostics = (diagnostics or "").replace(password, "[REDACTED]")
        if log_output:
            self.update(state["revision"], log=output + diagnostics)
        elif diagnostics:
            self.update(state["revision"], log=diagnostics)
        if process.returncode:
            raise TerraformError(f"terraform {args[0]} fejlede: {(output + diagnostics)[-2000:]}")
        return output

    def stream_apply(self, state, password, env, args):
        try:
            process = subprocess.Popen(
                ["terraform", *args], cwd=self.workspace(state), env=env, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
            )
        except FileNotFoundError:
            raise TerraformError("Terraform mangler på portal-serveren. Kør scripts/install-terraform.sh som root.") from None

        messages = queue.Queue()

        def read_output():
            try:
                with process.stdout:
                    for line in process.stdout:
                        messages.put(("line", line))
            except (OSError, UnicodeError) as error:
                messages.put(("error", error))
            finally:
                messages.put(("end", None))

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        deadline = time.monotonic() + TERRAFORM_TIMEOUT
        planned = {change["address"] for change in state["changes"] if "create" in change["actions"]}
        completed = set()
        output = []
        raw_output = []
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(process.args, TERRAFORM_TIMEOUT)
                try:
                    kind, line = messages.get(timeout=remaining)
                except queue.Empty:
                    raise subprocess.TimeoutExpired(process.args, TERRAFORM_TIMEOUT) from None
                if kind == "end":
                    break
                if kind == "error":
                    raise TerraformError(f"Kunne ikke læse Terraform-loggen: {line}") from line
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    raw_output.append(line)
                    continue
                if not isinstance(event, dict):
                    raw_output.append(line)
                    continue
                message = event.get("@message", "")
                if not isinstance(message, str):
                    raise TerraformError("Terraform returnerede en ugyldig logmeddelelse.")
                diagnostic = event.get("diagnostic") or {}
                if isinstance(diagnostic, dict) and isinstance(diagnostic.get("detail"), str):
                    message += "\n" + diagnostic["detail"]
                message = message.replace(password, "[REDACTED]")
                if message:
                    output.append(message)
                    self.update(state["revision"], log=message)
                hook = event.get("hook") if isinstance(event.get("hook"), dict) else {}
                resource = hook.get("resource") if isinstance(hook.get("resource"), dict) else {}
                address = resource.get("addr")
                if event.get("type") == "apply_complete" and hook.get("action") == "create" \
                        and address in planned and address not in completed:
                    completed.add(address)
                    self.update(state["revision"], progress={"completed": len(completed), "total": len(planned)})
            remaining = max(0, deadline - time.monotonic())
            process.wait(timeout=remaining)
            if raw_output:
                raw = "".join(raw_output).replace(password, "[REDACTED]")
                output.append(raw)
                self.update(state["revision"], log=raw)
            if process.returncode:
                raise TerraformError(f"terraform apply fejlede: {' '.join(output)[-2000:]}")
            return "\n".join(output)
        except subprocess.TimeoutExpired:
            raise TerraformError("terraform apply tog over 30 minutter og blev stoppet.") from None
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
            reader.join(timeout=1)

    def plan(self, state, password):
        try:
            self.verify_files(state)
            self.command(state, password, "init", "-input=false", "-no-color")
            self.command(state, password, "validate", "-no-color")
            self.command(state, password, "plan", "-input=false", "-no-color", "-lock-timeout=60s",
                         "-out=approved.tfplan")
            plan = json.loads(self.command(state, password, "show", "-json", "approved.tfplan", log_output=False))
            changes = summarize_plan(plan)
            digest = hashlib.sha256((self.workspace(state) / "approved.tfplan").read_bytes()).hexdigest()
            self.update(state["revision"], status="ready", changes=changes, plan_hash=digest,
                        message="Gennemse koden og planen. Intet ændres, før du godkender.")
        except (TerraformError, OSError, ValueError, ProxmoxError) as error:
            self.update(state["revision"], status="error", message=str(error), log=str(error))

    def approve(self, approval):
        with self.lock:
            if self.busy():
                raise TerraformError("Terraform kører allerede.")
            state = (self.load_session() or {}).get("terraform", {})
            if state.get("status") != "ready" or state.get("revision") != approval.revision:
                raise TerraformError("Planen er ikke længere klar/aktuel. Generér og gennemse en ny plan.")
            if any("delete" in change["actions"] for change in state["changes"]) and not approval.confirm_deletions:
                raise TerraformError("Planen sletter/erstatter VM'er. Bekræft udtrykkeligt sletningerne.")
            self.verify_files(state)
            digest = hashlib.sha256((self.workspace(state) / "approved.tfplan").read_bytes()).hexdigest()
            if digest != state["plan_hash"]:
                raise TerraformError("Den gemte plan er ændret. Generér en ny plan.")
            password = self.load_password()
            if not password:
                raise TerraformError("Proxmox-login mangler.")
            self.validate_vm_names(ConfigurationInput.model_validate(state["input"]), self.load_session(), password, state)
            total = len({change["address"] for change in state["changes"] if "create" in change["actions"]})
            self.update(state["revision"], status="applying", message="Udfører den godkendte plan...",
                        progress={"completed": 0, "total": total})
            self.thread = threading.Thread(target=self.apply, args=(state, password), daemon=True)
            self.thread.start()

    def remove_orphans(self, state, password):
        try:
            remove_orphan_cloudinit_drives(self.load_session(), password, state["vms"],
                                           lambda line: self.update(state["revision"], log=line))
        except (ProxmoxError, OSError, ValueError, KeyError) as error:
            self.update(state["revision"], log=f"Kunne ikke rydde efterladte cloud-init-drev op: {error}")

    def apply(self, state, password):
        try:
            self.verify_files(state)
            self.remove_orphans(state, password)
            parallelism = MAX_PARALLEL_CHANGES if state.get("input", {}).get("parallel", False) else 1
            self.command(state, password, "apply", "-json", "-input=false", "-no-color", "-lock-timeout=60s",
                         f"-parallelism={parallelism}", "approved.tfplan")
            outputs = json.loads(self.command(state, password, "output", "-json", log_output=False))
            self.update(state["revision"], status="done", outputs=outputs.get("vms", {}).get("value", {}),
                        addresses={vm["key"]: vm["ip"] for vm in state["vms"]},
                        message="Den godkendte Terraform-plan er udført. Du kan nu tilføje/fjerne services og generere en ny plan.")
        except (TerraformError, OSError, ValueError) as error:
            self.update(state["revision"], status="error", message=str(error), log=str(error))

    def reset(self):
        with self.lock:
            if self.busy():
                raise TerraformError("Terraform kører. Vent til kørslen er færdig, før du starter forfra.")
            state = (self.load_session() or {}).get("terraform", {})
            if state:
                workspace = self.workspace(state)
                if workspace.exists():
                    shutil.rmtree(workspace)
            key_directory = self.root / "ssh"
            if key_directory.exists():
                shutil.rmtree(key_directory)
