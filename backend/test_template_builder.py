import unittest
from unittest.mock import Mock, patch

import main
import template_builder as builder
from fastapi import HTTPException
from proxmox_cluster import ProxmoxError


class TemplateLocationTests(unittest.TestCase):
    def setUp(self):
        self.session = {
            "nodes": [{"hostname": "hv-a", "ip": "10.0.0.11"},
                      {"hostname": "hv-b", "ip": "10.0.0.12"}],
            "create_cluster": True,
            "ceph_pool": "shared-vms",
        }

    def test_locations_use_discovered_nodes_and_storage_names(self):
        api = Mock()
        api.get.return_value = [
            {"storage": "ssd-local", "active": 1},
            {"storage": "shared-vms", "active": 1, "shared": 1},
            {"storage": "offline", "active": 0},
            {"storage": "disabled", "active": 1, "enabled": 0},
        ]
        with patch.object(builder, "ProxmoxAPI", return_value=api) as client:
            locations = builder.template_locations(self.session, "password")
        self.assertEqual(client.call_args_list[1].args[0], "10.0.0.12")
        self.assertEqual(locations, [
            {"node": node, "storage": storage, "shared": shared}
            for node in ("hv-a", "hv-b")
            for storage, shared in (("ssd-local", False), ("shared-vms", True))
        ])

    def test_explicit_storage_cannot_silently_fall_back_to_ceph(self):
        self.session["template"] = {"node": "hv-b", "storage": "ssd-local"}
        api = Mock()
        api.get.return_value = [{"storage": "shared-vms", "active": 1}]
        with self.assertRaisesRegex(ProxmoxError, "ssd-local"):
            builder.choose_storage(api, "hv-b", self.session)
        api.get.return_value.append({"storage": "ssd-local", "active": 1})
        self.assertEqual(builder.choose_storage(api, "hv-b", self.session), "ssd-local")

    def test_build_uses_selected_node_for_download_and_disk_import(self):
        self.session["template"] = {"node": "hv-b", "storage": "ssd-local"}
        api = Mock()

        def get(path, params=None):
            if path == "/nodes/hv-b/storage":
                return [{"storage": "ssd-local", "active": 1}]
            if path == "/nodes/hv-b/network":
                return [{"iface": "vmbr2"}]
            if path == "/storage/local":
                return {"content": "import"}
            return []

        api.get.side_effect = get
        with patch.object(builder, "ProxmoxAPI", return_value=api) as client:
            result = builder.build_template(self.session, "password", "ubuntu.img",
                                            "http://portal/image", "", "26.04", Mock())
        client.assert_called_once_with("10.0.0.12", "password")
        self.assertEqual((result["node"], result["storage"]), ("hv-b", "ssd-local"))
        api.post.assert_any_call("/nodes/hv-b/storage/local/download-url", {
            "content": "import", "filename": "ubuntu.qcow2", "url": "http://portal/image",
        })
        api.post.assert_any_call("/nodes/hv-b/qemu/9000/config", {
            "scsi0": "ssd-local:0,import-from=local:import/ubuntu.qcow2,discard=on",
        })

    def test_existing_template_reports_actual_location_without_modification(self):
        api = Mock()
        api.get.side_effect = [
            [{"name": "ubuntu-26.04-cloudinit", "vmid": 9000, "node": "hv-b", "template": 1}],
            {"scsi0": "shared-vms:base-9000-disk-0,discard=on"},
        ]
        with patch.object(builder, "ProxmoxAPI", return_value=api):
            result = builder.build_template(self.session, "password", "ubuntu.img",
                                            "http://portal/image", "", "26.04", Mock())
        self.assertEqual((result["node"], result["storage"]), ("hv-b", "shared-vms"))
        api.post.assert_not_called()
        api.delete.assert_not_called()

    def test_existing_session_without_storage_reads_actual_disk_location(self):
        self.session["template"] = {"status": "done", "node": "hv-b", "vmid": 9000}
        api = Mock()
        api.get.return_value = {"scsi0": "existing-pool:base-9000-disk-0,discard=on"}
        with patch.object(main, "load_session", return_value=self.session), \
                patch.object(main, "template_readiness", return_value=(True, "")), \
                patch.object(main, "load_password", return_value="password"), \
                patch.object(main.setup_assets, "ubuntu_version", return_value="26.04"), \
                patch.object(main.proxmox_cluster, "ProxmoxAPI", return_value=api):
            result = main.template_status()
        self.assertEqual(result["template"]["storage"], "existing-pool")
        self.assertNotIn("storage", self.session["template"])
        api.post.assert_not_called()

    def test_existing_session_with_unknown_disk_location_fails_explicitly(self):
        self.session["template"] = {"status": "done", "node": "hv-b", "vmid": 9000}
        api = Mock()
        api.get.return_value = {}
        with patch.object(main, "load_session", return_value=self.session), \
                patch.object(main, "template_readiness", return_value=(True, "")), \
                patch.object(main, "load_password", return_value="password"), \
                patch.object(main.setup_assets, "ubuntu_version", return_value="26.04"), \
                patch.object(main.proxmox_cluster, "ProxmoxAPI", return_value=api):
            with self.assertRaises(HTTPException) as error:
                main.template_status()
        self.assertEqual(error.exception.status_code, 502)

    def test_build_rejects_unknown_node_and_completed_template(self):
        for template, node, code in (({}, "unknown", 400), ({"status": "done"}, "hv-b", 409)):
            with self.subTest(template=template):
                self.session["template"] = template
                with patch.object(main, "load_session", return_value=self.session), \
                        patch.object(main, "template_readiness", return_value=(True, "")), \
                        patch.object(main, "template_thread", None), \
                        patch.object(main, "save_session") as save:
                    with self.assertRaises(HTTPException) as error:
                        main.start_template_build(main.TemplateTarget(node=node, storage="ssd-local"))
                    self.assertEqual(error.exception.status_code, code)
                    save.assert_not_called()

    def test_build_endpoint_saves_validated_target_for_worker(self):
        api = Mock()
        api.get.return_value = [{"storage": "ssd-local", "active": 1}]
        with patch.object(main, "load_session", return_value=self.session), \
                patch.object(main, "template_readiness", return_value=(True, "")), \
                patch.object(main, "load_password", return_value="password"), \
                patch.object(main, "template_thread", None), \
                patch.object(main, "save_session") as save, \
                patch.object(main.proxmox_cluster, "ProxmoxAPI", return_value=api) as client, \
                patch.object(main.setup_assets, "ubuntu_version", return_value="26.04"), \
                patch.object(main.threading, "Thread") as thread:
            main.start_template_build(main.TemplateTarget(node="hv-b", storage="ssd-local"))
            client.assert_called_once_with("10.0.0.12", "password")
            saved = save.call_args.args[0]["template"]
            self.assertEqual((saved["node"], saved["storage"], saved["status"]),
                             ("hv-b", "ssd-local", "running"))
            thread.return_value.start.assert_called_once()

    def test_build_endpoint_rejects_storage_that_is_no_longer_active(self):
        api = Mock()
        api.get.return_value = [{"storage": "shared-vms", "active": 1}]
        with patch.object(main, "load_session", return_value=self.session), \
                patch.object(main, "template_readiness", return_value=(True, "")), \
                patch.object(main, "load_password", return_value="password"), \
                patch.object(main, "template_thread", None), \
                patch.object(main, "save_session") as save, \
                patch.object(main.proxmox_cluster, "ProxmoxAPI", return_value=api):
            with self.assertRaises(HTTPException) as error:
                main.start_template_build(main.TemplateTarget(node="hv-b", storage="ssd-local"))
            self.assertEqual(error.exception.status_code, 400)
            save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
