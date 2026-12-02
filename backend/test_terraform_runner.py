import base64
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import terraform_runner as runner


ROOT = Path(__file__).resolve().parent.parent
KEY = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"x" * 32).decode()


def session_fixture():
    return {
        "create_cluster": True, "cluster": {"status": "done"},
        "network_prefix_length": 22, "gateway": "10.40.4.254",
        "dns": "10.40.4.53", "domain": "example.test", "server_address": "10.40.4.2",
        "nodes": [{"hostname": "hv-a", "ip": "10.40.4.11"},
                  {"hostname": "hv-b", "ip": "10.40.4.12"}],
        "template": {"status": "done", "name": "ubuntu-test", "vmid": 9100, "node": "hv-b", "storage": "shared-data"},
    }


def options_fixture():
    return {
        "api_ip": "10.40.4.11",
        "network": {"cidr": "10.40.4.0/22", "prefix_length": 22, "gateway": "10.40.4.254",
                    "dns": ["10.40.4.53"], "domain": "example.test", "start_ip": "10.40.4.1"},
        "template": {"name": "ubuntu-test", "vmid": 9100, "node": "hv-b",
                     "storage": "shared-data", "minimum_disk": 4},
        "nodes": [{"name": node, "storages": [{"name": "shared-data", "shared": True},
                                           {"name": "fast-local", "shared": False}],
                   "bridges": ["bridge-lab"]} for node in ("hv-a", "hv-b")],
    }


def service(key="monitor", **overrides):
    return {"key": key, "name": key, "node": "hv-a", "storage": "shared-data", "bridge": "bridge-lab",
            "cores": 2, "memory": 2048, "disk": 20, **overrides}


def configuration(vms=None):
    return runner.ConfigurationInput(start_ip="10.40.4.100", ssh_keys=[KEY],
                                     vms=[service()] if vms is None else vms)


class RenderingTests(unittest.TestCase):
    def test_extra_vm_filename_uses_name_but_resource_identity_stays_stable(self):
        data = configuration([service("svc-123", name="my-server")])
        files, _ = runner.render_files(data, session_fixture(), options_fixture(), ROOT / "backend/templates")
        self.assertIn("vm-my-server.tf", files)
        self.assertIn('resource "proxmox_virtual_environment_vm" "svc-123"', files["vm-my-server.tf"])
        data.vms[0].name = "renamed-server"
        renamed, _ = runner.render_files(data, session_fixture(), options_fixture(), ROOT / "backend/templates")
        self.assertIn("vm-renamed-server.tf", renamed)
        self.assertIn('resource "proxmox_virtual_environment_vm" "svc-123"', renamed["vm-renamed-server.tf"])

    @unittest.skipUnless(shutil.which("terraform"), "Terraform is not installed")
    def test_renaming_file_does_not_replace_existing_terraform_resource(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            (workspace / "vm-svc-123.tf").write_text('resource "terraform_data" "svc-123" { input = "test" }\n')
            plugins = workspace / "plugins"
            plugins.mkdir()
            def terraform(*args):
                return subprocess.run(["terraform", *args], cwd=workspace, capture_output=True, text=True, check=True)
            terraform("init", "-backend=false", "-input=false", "-no-color", f"-plugin-dir={plugins}")
            terraform("apply", "-auto-approve", "-input=false", "-no-color")
            (workspace / "vm-svc-123.tf").rename(workspace / "vm-my-server.tf")
            terraform("plan", "-input=false", "-no-color", "-out=plan.tfplan")
            plan = json.loads(terraform("show", "-json", "plan.tfplan").stdout)
            self.assertEqual(plan["resource_changes"][0]["change"]["actions"], ["no-op"])

    def test_selected_services_use_real_template_placement_and_network(self):
        data = configuration([service(), service("proxy", node="hv-b", storage="fast-local")])
        files, vms = runner.render_files(data, session_fixture(), options_fixture(), ROOT / "backend/templates")
        self.assertEqual(set(files), {"main.tf", "vm-monitor.tf", "vm-proxy.tf"})
        self.assertIn('source  = "bpg/proxmox"', files["main.tf"])
        self.assertIn('node_name    = "hv-b"', files["vm-monitor.tf"])
        self.assertIn("vm_id        = 9100", files["vm-monitor.tf"])
        self.assertIn('datastore_id = "fast-local"', files["vm-proxy.tf"])
        self.assertIn('address = "10.40.4.101/22"', files["vm-proxy.tf"])
        self.assertIn('gateway = "10.40.4.254"', files["vm-proxy.tf"])
        self.assertNotIn("password", "".join(files.values()))
        self.assertEqual(vms[0]["ip"], "10.40.4.100")

    def test_removal_keeps_remaining_service_ip_and_new_service_does_not_reuse_it(self):
        session = session_fixture()
        session["terraform"] = {"addresses": {"removed": "10.40.4.100", "monitor": "10.40.4.101"}}
        vms, _ = runner.prepare_services(configuration([service(), service("new")]), session, options_fixture())
        self.assertEqual([vm["ip"] for vm in vms], ["10.40.4.101", "10.40.4.102"])
        deletion = runner.ConfigurationInput(start_ip="10.40.4.100", vms=[])
        files, _ = runner.render_files(deletion, session, options_fixture(), ROOT / "backend/templates")
        self.assertEqual(set(files), {"main.tf"})

    def test_rejects_invalid_placement_duplicate_names_reserved_ip_and_small_disk(self):
        cases = [
            [service(node="not-in-cluster")], [service(storage="offline")],
            [service(bridge="vmbr99")], [service(disk=2)],
            [service(ip="10.40.4.254")], [service(ip="192.0.2.1")],
            [service(), service("other", name="monitor")],
        ]
        for services in cases:
            with self.subTest(services=services), self.assertRaises((runner.TerraformError, ValueError)):
                runner.prepare_services(configuration(services), session_fixture(), options_fixture())

    def test_hcl_interpolation_in_ssh_comments_is_escaped(self):
        data = configuration()
        data.ssh_keys = [KEY + " ${file(\"/secret\")} %{if true}"]
        files, _ = runner.render_files(data, session_fixture(), options_fixture(), ROOT / "backend/templates")
        self.assertIn("$${file", files["vm-monitor.tf"])
        self.assertIn("%%{if", files["vm-monitor.tf"])

    def test_selected_vms_require_manual_keys_when_portal_access_is_disabled(self):
        data = configuration()
        data.ssh_keys = []
        with self.assertRaisesRegex(runner.TerraformError, "SSH-nøgle"):
            runner.render_files(data, session_fixture(), options_fixture(), ROOT / "backend/templates")

    def test_discovery_uses_node_specific_bridges_storages_and_template_size(self):
        api = Mock()
        def get(path, params=None):
            if path.endswith("/storage"):
                return [{"storage": "custom-pool", "active": 1, "shared": 1},
                        {"storage": "offline", "active": 0}]
            if path.endswith("/network"):
                return [{"iface": "custom-bridge"}]
            return {"template": 1, "scsi0": "custom-pool:base-9100-disk-0,size=3584M"}
        api.get.side_effect = get
        with patch.object(runner, "ProxmoxAPI", return_value=api):
            options = runner.discover_options(session_fixture(), "password")
        self.assertEqual(options["template"]["minimum_disk"], 4)
        self.assertEqual(options["nodes"][1]["name"], "hv-b")
        self.assertEqual(options["nodes"][1]["bridges"], ["custom-bridge"])
        self.assertEqual(options["nodes"][1]["storages"], [{"name": "custom-pool", "shared": True}])

    def test_only_cloudinit_drives_without_a_vm_are_removed_before_apply(self):
        api = Mock()
        def get(path, params=None):
            if path == "/cluster/resources":
                return [{"vmid": 101}, {"vmid": 9100}]
            return [{"volid": "shared-data:vm-101-cloudinit"}, {"volid": "shared-data:vm-106-cloudinit"},
                    {"volid": "shared-data:vm-107-disk-0"}, {"volid": "shared-data:base-9100-disk-0"}]
        api.get.side_effect = get
        api.delete.return_value = "UPID:hv-a:1"
        vms = [service("a"), service("b")]
        with patch.object(runner, "ProxmoxAPI", return_value=api):
            removed = runner.remove_orphan_cloudinit_drives(session_fixture(), "password", vms, Mock())
        self.assertEqual(removed, ["shared-data:vm-106-cloudinit"])
        api.delete.assert_called_once_with("/nodes/hv-a/storage/shared-data/content/shared-data:vm-106-cloudinit")
        api.wait_task.assert_called_once_with("hv-a", "UPID:hv-a:1")


class FakeManager(runner.TerraformManager):
    def validate_vm_names(self, data, session, password, previous):
        pass

    def remove_orphans(self, state, password):
        pass

    def command(self, state, password, *args, log_output=True):
        self.calls.append(args)
        if args[0] == "plan":
            (self.workspace(state) / "approved.tfplan").write_bytes(b"saved-plan")
        if args[0] == "show":
            return json.dumps({"resource_changes": self.planned_changes})
        if args[0] == "output":
            return '{"vms": {"value": {}}}'
        return ""


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = session_fixture()
        self.manager = FakeManager(self.temp.name, lambda: copy.deepcopy(self.session),
                                   self.save, lambda: "secret-password", threading.RLock())
        self.manager.templates = ROOT / "backend/templates"
        self.manager.calls = []
        self.manager.planned_changes = [{
            "type": "proxmox_virtual_environment_vm", "address": "proxmox_virtual_environment_vm.monitor",
            "change": {"actions": ["create"], "after": {"name": "monitor", "node_name": "hv-a"}},
        }]

    def save(self, data):
        self.session = copy.deepcopy(data)

    def generate(self, data=None):
        with patch.object(runner, "discover_options", return_value=options_fixture()):
            self.manager.generate(data or configuration())
        self.manager.thread.join(timeout=5)
        self.assertFalse(self.manager.busy())
        self.assertEqual(self.manager.status()["status"], "ready")
        return self.session["terraform"]

    def test_plan_never_applies_until_exact_revision_is_approved(self):
        state = self.generate()
        self.assertNotIn("apply", [args[0] for args in self.manager.calls])
        with self.assertRaises(runner.TerraformError):
            self.manager.approve(runner.ApprovalInput(revision="old-revision"))
        self.manager.approve(runner.ApprovalInput(revision=state["revision"]))
        self.manager.thread.join(timeout=5)
        self.assertEqual(self.manager.status()["status"], "done")
        self.assertEqual(self.session["terraform"]["addresses"], {"monitor": "10.40.4.100"})
        self.assertTrue(any(args[0] == "apply" and args[-1] == "approved.tfplan" for args in self.manager.calls))
        self.assertIn("-parallelism=1", next(args for args in self.manager.calls if args[0] == "apply"))

    def test_cluster_names_allow_only_the_same_managed_vm(self):
        api = Mock()
        api.get.return_value = [
            {"type": "qemu", "vmid": 123, "node": "hv-b", "name": "Monitor"},
            {"type": "qemu", "vmid": 124, "node": "hv-a", "name": "Other"},
        ]
        with patch.object(runner, "ProxmoxAPI", return_value=api), \
                patch.object(self.manager, "managed_vm_ids", return_value={"monitor": ("123", "hv-a")}):
            runner.TerraformManager.validate_vm_names(self.manager, configuration(), self.session, "password", {})
            data = configuration([service("new", name="OTHER")])
            with self.assertRaises(runner.DuplicateVMName):
                runner.TerraformManager.validate_vm_names(self.manager, data, self.session, "password", {})
            api.get.return_value.append({"type": "lxc", "vmid": 125, "name": "monitor"})
            with self.assertRaises(runner.DuplicateVMName):
                runner.TerraformManager.validate_vm_names(self.manager, configuration(), self.session, "password", {})

    def test_duplicate_selected_names_and_failed_discovery_block_generation(self):
        data = configuration([service(), service("other", name="MONITOR")])
        with self.assertRaises(runner.DuplicateVMName):
            runner.TerraformManager.validate_vm_names(self.manager, data, self.session, "password", {})
        api = Mock()
        api.get.return_value = None
        with patch.object(runner, "ProxmoxAPI", return_value=api):
            with self.assertRaisesRegex(runner.TerraformError, "VM-navne"):
                runner.TerraformManager.validate_vm_names(self.manager, configuration(), self.session, "password", {})

    def test_conflict_detected_at_approval_does_not_start_apply(self):
        state = self.generate()
        with patch.object(self.manager, "validate_vm_names", side_effect=runner.DuplicateVMName("monitor")):
            with self.assertRaises(runner.DuplicateVMName):
                self.manager.approve(runner.ApprovalInput(revision=state["revision"]))
        self.assertNotIn("apply", [args[0] for args in self.manager.calls])
        self.assertEqual(self.session["terraform"]["status"], "ready")

    def test_noncluster_nodes_do_not_share_vmid_identity(self):
        session = session_fixture()
        session["create_cluster"] = False
        apis = [Mock(), Mock()]
        apis[0].get.return_value = [{"type": "qemu", "node": "hv-a", "vmid": 123, "name": "monitor"}]
        apis[1].get.return_value = []
        with patch.object(runner, "ProxmoxAPI", side_effect=apis), \
                patch.object(self.manager, "managed_vm_ids", return_value={"monitor": ("123", "hv-b")}):
            with self.assertRaises(runner.DuplicateVMName):
                runner.TerraformManager.validate_vm_names(self.manager, configuration(), session, "password", {})

    def test_managed_vm_ids_read_terraform_json_state(self):
        state = self.generate()
        (self.manager.workspace(state) / "terraform.tfstate").write_text("{}")
        result = Mock(returncode=0, stdout=json.dumps({"values": {"root_module": {"resources": [
            {"mode": "managed", "type": "proxmox_virtual_environment_vm", "name": "monitor",
             "values": {"vm_id": 123, "node_name": "hv-b"}},
        ]}}}))
        with patch.object(runner.subprocess, "run", return_value=result):
            self.assertEqual(self.manager.managed_vm_ids(state), {"monitor": ("123", "hv-b")})
        result.returncode = 1
        with patch.object(runner.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(runner.TerraformError, "Terraform-state"):
                self.manager.managed_vm_ids(state)

    def test_parallel_apply_is_capped_to_avoid_storage_lock_timeouts(self):
        data = configuration([])
        data.parallel = True
        self.manager.planned_changes = [{
            "type": "proxmox_virtual_environment_vm", "address": f"proxmox_virtual_environment_vm.vm{i}",
            "change": {"actions": ["delete"], "after": None, "before": {"name": f"vm{i}", "node_name": "hv-a"}},
        } for i in range(12)]
        state = self.generate(data)
        self.assertTrue(state["input"]["parallel"])
        self.manager.approve(runner.ApprovalInput(revision=state["revision"], confirm_deletions=True))
        self.manager.thread.join(timeout=5)
        self.assertEqual(self.manager.status()["status"], "done")
        self.assertIn("-parallelism=4", next(args for args in self.manager.calls if args[0] == "apply"))

    def test_older_plan_without_parallel_setting_remains_serial(self):
        state = self.generate()
        del self.session["terraform"]["input"]["parallel"]
        self.manager.approve(runner.ApprovalInput(revision=state["revision"]))
        self.manager.thread.join(timeout=5)
        self.assertEqual(self.manager.status()["status"], "done")
        self.assertIn("-parallelism=1", next(args for args in self.manager.calls if args[0] == "apply"))

    def test_removal_preserves_state_and_requires_extra_deletion_confirmation(self):
        first = self.generate()
        workspace = self.manager.workspace(first)
        (workspace / "terraform.tfstate").write_text("existing-state")
        self.manager.planned_changes[0]["change"] = {
            "actions": ["delete"], "after": None, "before": {"name": "monitor", "node_name": "hv-a"},
        }
        state = self.generate(configuration([]))
        self.assertEqual(self.manager.workspace(state), workspace)
        self.assertEqual((workspace / "terraform.tfstate").read_text(), "existing-state")
        self.assertFalse((workspace / "vm-monitor.tf").exists())
        with self.assertRaisesRegex(runner.TerraformError, "Bekræft"):
            self.manager.approve(runner.ApprovalInput(revision=state["revision"]))
        self.manager.approve(runner.ApprovalInput(revision=state["revision"], confirm_deletions=True))
        self.manager.thread.join(timeout=5)
        self.assertEqual(self.manager.status()["status"], "done")
        self.assertEqual(self.session["terraform"]["addresses"], {})

    def test_changed_files_or_plan_cannot_be_applied(self):
        state = self.generate()
        workspace = self.manager.workspace(state)
        original = (workspace / "main.tf").read_text()
        (workspace / "main.tf").write_text("changed")
        with self.assertRaisesRegex(runner.TerraformError, "filerne"):
            self.manager.approve(runner.ApprovalInput(revision=state["revision"]))
        (workspace / "main.tf").write_text(original)
        (workspace / "approved.tfplan").write_bytes(b"changed")
        with self.assertRaisesRegex(runner.TerraformError, "gemte plan"):
            self.manager.approve(runner.ApprovalInput(revision=state["revision"]))

    def test_cli_password_is_only_in_environment_and_is_redacted_in_logs(self):
        state = self.generate()
        process = Mock(returncode=0)
        process.communicate.return_value = ("example secret-password error", None)
        with patch.object(runner.subprocess, "Popen", return_value=process) as popen:
            runner.TerraformManager.command(self.manager, state, "secret-password", "validate", "-no-color")
        self.assertNotIn("secret-password", str(popen.call_args.args))
        self.assertEqual(popen.call_args.kwargs["env"]["PROXMOX_VE_PASSWORD"], "secret-password")
        self.assertNotIn("secret-password", "\n".join(self.manager.status()["log"]))

    def test_apply_streams_unique_creation_progress_and_redacts_failure(self):
        state = self.generate()
        state["changes"] = [
            {"address": "proxmox_virtual_environment_vm.monitor", "actions": ["create"]},
            {"address": "proxmox_virtual_environment_vm.proxy", "actions": ["delete", "create"]},
            {"address": "proxmox_virtual_environment_vm.old", "actions": ["delete"]},
        ]
        self.session["terraform"]["changes"] = state["changes"]
        event = lambda address, action="create": {
            "type": "apply_complete", "@message": f"{address}: complete",
            "hook": {"action": action, "resource": {"addr": address}},
        }
        first = [event("proxmox_virtual_environment_vm.monitor"),
                 event("proxmox_virtual_environment_vm.monitor"),
                 event("proxmox_virtual_environment_vm.old", "delete"),
                 event("proxmox_virtual_environment_vm.unknown")]
        last = [event("proxmox_virtual_environment_vm.proxy"),
                {"type": "diagnostic", "@message": "error",
                 "diagnostic": {"detail": "example secret-password failure"}}]
        script = (
            "import json,time,sys\n"
            f"events={first!r}\n"
            "for event in events: print(json.dumps(event), flush=True)\n"
            "time.sleep(0.7)\n"
            f"events={last!r}\n"
            "for event in events: print(json.dumps(event), flush=True)\n"
            "sys.exit(1)\n"
        )
        real_popen = subprocess.Popen
        errors = []

        def fake_popen(args, **kwargs):
            self.assertIn("-json", args)
            return real_popen([sys.executable, "-u", "-c", script], **kwargs)

        def run():
            try:
                runner.TerraformManager.command(self.manager, state, "secret-password", "apply", "-json")
            except runner.TerraformError as error:
                errors.append(str(error))

        with patch.object(runner.subprocess, "Popen", side_effect=fake_popen):
            worker = threading.Thread(target=run)
            worker.start()
            deadline = time.monotonic() + 5
            while self.session["terraform"].get("progress", {}).get("completed") != 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(worker.is_alive())
            self.assertEqual(self.session["terraform"]["progress"], {"completed": 1, "total": 2})
            worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.session["terraform"]["progress"], {"completed": 2, "total": 2})
        self.assertEqual(len(errors), 1)
        self.assertIn("example [REDACTED] failure", errors[0])
        self.assertNotIn("secret-password", "\n".join(self.session["terraform"]["log"]))

    def test_apply_timeout_stops_process_and_retains_completed_progress(self):
        state = self.generate()
        event = {"type": "apply_complete", "@message": "created",
                 "hook": {"action": "create", "resource": {"addr": state["changes"][0]["address"]}}}
        script = f"import json,time\nprint(json.dumps({event!r}), flush=True)\ntime.sleep(10)\n"
        real_popen = subprocess.Popen
        processes = []

        def fake_popen(args, **kwargs):
            process = real_popen([sys.executable, "-u", "-c", script], **kwargs)
            processes.append(process)
            return process

        with patch.object(runner, "TERRAFORM_TIMEOUT", 0.3), \
                patch.object(runner.subprocess, "Popen", side_effect=fake_popen):
            with self.assertRaisesRegex(runner.TerraformError, "30 minutter"):
                runner.TerraformManager.command(self.manager, state, "secret-password", "apply", "-json")
        self.assertIsNotNone(processes[0].poll())
        self.assertEqual(self.session["terraform"]["progress"], {"completed": 1, "total": 1})

    @unittest.skipUnless(shutil.which("terraform"), "Terraform is not installed")
    def test_apply_progress_with_real_terraform_json_events(self):
        state = self.generate()
        state["changes"] = [{"address": "terraform_data.example", "actions": ["create"]}]
        workspace = Path(self.temp.name) / "local-terraform-test"
        workspace.mkdir()
        (workspace / "main.tf").write_text('resource "terraform_data" "example" { input = "test" }\n')
        plugins = workspace / "plugins"
        plugins.mkdir()
        subprocess.run(["terraform", "init", "-backend=false", "-input=false", "-no-color",
                        f"-plugin-dir={plugins}"], cwd=workspace, capture_output=True, text=True, check=True)
        subprocess.run(["terraform", "plan", "-input=false", "-no-color", "-out=approved.tfplan"],
                       cwd=workspace, capture_output=True, text=True, check=True)
        with patch.object(self.manager, "workspace", return_value=workspace):
            runner.TerraformManager.command(self.manager, state, "secret-password", "apply", "-json",
                                            "-input=false", "-no-color", "approved.tfplan")
        self.assertEqual(self.session["terraform"]["progress"], {"completed": 1, "total": 1})
        self.assertTrue(any("Creation complete" in line for line in self.session["terraform"]["log"]))

    def test_portal_key_is_created_reused_kept_private_and_removed_on_reset(self):
        data = configuration()
        data.portal_ssh_key = True
        data.ssh_keys = []
        state = self.generate(data)
        private_key = self.manager.root / "ssh" / "id_ed25519"
        private_contents = private_key.read_text()
        public_key = state["portal_public_key"]
        self.assertIn(public_key, state["files"]["vm-monitor.tf"])
        self.assertEqual(state["input"]["ssh_keys"], [])
        self.assertTrue(state["input"]["portal_ssh_key"])
        self.assertEqual(private_key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(private_key.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(private_contents, json.dumps(self.manager.status()))
        self.assertNotIn("PRIVATE KEY", json.dumps(self.manager.status()))
        second = self.generate(data)
        self.assertEqual(second["portal_public_key"], public_key)
        self.assertEqual(private_key.read_text(), private_contents)
        self.assertEqual(second["workspace"], state["workspace"])
        self.manager.reset()
        self.assertFalse(private_key.parent.exists())
        self.assertFalse(self.manager.workspace(second).exists())

    def test_portal_key_supplements_manual_keys_and_opt_out_keeps_manual_input(self):
        data = configuration()
        data.portal_ssh_key = True
        state = self.generate(data)
        public_key = state["portal_public_key"]
        self.assertIn(KEY, state["files"]["vm-monitor.tf"])
        self.assertIn(public_key, state["files"]["vm-monitor.tf"])
        self.assertEqual(state["input"]["ssh_keys"], [KEY])
        data.portal_ssh_key = False
        state = self.generate(data)
        self.assertIn(KEY, state["files"]["vm-monitor.tf"])
        self.assertNotIn(public_key, state["files"]["vm-monitor.tf"])
        self.assertEqual(self.manager.portal_public_key(create=False), public_key)

    def test_disabled_portal_access_and_empty_desired_state_do_not_create_a_key(self):
        self.generate()
        self.assertFalse((self.manager.root / "ssh").exists())
        data = configuration([])
        data.portal_ssh_key = True
        data.ssh_keys = []
        state = self.generate(data)
        self.assertEqual(set(state["files"]), {"main.tf"})
        self.assertFalse((self.manager.root / "ssh").exists())

    def test_missing_portal_key_blocks_approval_and_regeneration_without_rotating_identity(self):
        data = configuration()
        data.portal_ssh_key = True
        state = self.generate(data)
        private_key = self.manager.root / "ssh" / "id_ed25519"
        private_key.unlink()
        with self.assertRaisesRegex(runner.TerraformError, "private SSH-nøgle mangler"):
            self.manager.approve(runner.ApprovalInput(revision=state["revision"]))
        with patch.object(runner, "discover_options", return_value=options_fixture()):
            with self.assertRaisesRegex(runner.TerraformError, "private SSH-nøgle mangler"):
                self.manager.generate(data)
        self.assertFalse(private_key.exists())

    def test_missing_key_generator_reports_an_actionable_error(self):
        data = configuration()
        data.portal_ssh_key = True
        with patch.object(runner, "discover_options", return_value=options_fixture()):
            with patch.object(runner.subprocess, "run", side_effect=FileNotFoundError):
                with self.assertRaisesRegex(runner.TerraformError, "openssh-client"):
                    self.manager.generate(data)
        self.assertNotIn("terraform", self.session)
        self.manager.reset()
        self.assertFalse((self.manager.root / "ssh").exists())


if __name__ == "__main__":
    unittest.main()
