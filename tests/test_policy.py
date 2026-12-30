"""Tests for operation-scoped Polkit authorization."""

from __future__ import annotations

from pathlib import Path
import unittest
import xml.etree.ElementTree as ET


POLICY = (
    Path(__file__).resolve().parent.parent
    / "packaging/io.github.vinnavannewton.monitorize-vkms.policy"
)
ACTION_PREFIX = "io.github.vinnavannewton.monitorize-vkms."
HELPER_PATH = "/usr/libexec/monitorize-vkms/monitorize-vkms-helper"


class TestPolkitPolicy(unittest.TestCase):
    def test_unique_dbus_methods(self):
        xml = next(POLICY.parent.glob('*.xml'))
        names = [method.attrib['name'] for method in ET.parse(xml).findall('./interface/method')]
        self.assertIn('CreateDisplayUnattended', names)
        self.assertIn('GetAuthorizationState', names)
        self.assertEqual(len(names), len(set(names)))

    def test_helper_operations_have_scoped_authorization(self):
        root = ET.parse(POLICY).getroot()
        actions = {action.attrib["id"]: action for action in root.findall("action")}
        expected = {
            "create": "auth_admin_keep",
            "create-named": "auth_admin_keep",
            "destroy-named": "yes",
            "destroy-all-named": "yes",
            "list-named": "yes",
            "create-custom": "auth_admin_keep",
            "destroy": "yes",
            "destroy-all": "yes",
            "status": "yes",
            "capability": "yes",
        }

        configuration = actions.pop(ACTION_PREFIX + 'configure-unattended')
        self.assertEqual(configuration.findtext('defaults/allow_active'), 'auth_admin')
        self.assertEqual(configuration.findtext("annotate[@key='org.freedesktop.policykit.exec.path']"), '/usr/libexec/monitorize-vkms/monitorize-vkms-authorization')
        recovery=actions.pop(ACTION_PREFIX+'recover')
        self.assertEqual(recovery.findtext('defaults/allow_active'),'auth_admin_keep')
        self.assertEqual(recovery.findtext('defaults/allow_any'),'no')
        self.assertEqual(recovery.findtext("annotate[@key='org.freedesktop.policykit.exec.path']"),'/usr/libexec/monitorize-vkms/monitorize-vkms-recovery')
        self.assertEqual(set(actions), {ACTION_PREFIX + name for name in expected})
        for operation, active_default in expected.items():
            with self.subTest(operation=operation):
                action = actions[ACTION_PREFIX + operation]
                annotations = {
                    item.attrib["key"]: item.text for item in action.findall("annotate")
                }
                self.assertEqual(
                    annotations["org.freedesktop.policykit.exec.path"], HELPER_PATH
                )
                self.assertEqual(
                    annotations["org.freedesktop.policykit.exec.argv1"], operation
                )
                self.assertEqual(action.findtext("defaults/allow_active"), active_default)

        destroy = actions[ACTION_PREFIX + "destroy"]
        self.assertEqual(destroy.findtext("defaults/allow_any"), "no")
        self.assertEqual(destroy.findtext("defaults/allow_inactive"), "no")

    def test_dbus_methods_dispatch_matching_polkit_actions(self):
        import ast
        dbus_path = Path(__file__).resolve().parent.parent / "monitorize_vkms/dbus_service.py"
        tree = ast.parse(dbus_path.read_text())
        root = ET.parse(POLICY).getroot()
        policy_actions = {action.attrib["id"]: action for action in root.findall("action")}

        dispatched = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "MonitorizeVkmsService":
                for item in node.body:
                    if not isinstance(item, ast.FunctionDef):
                        continue
                    for call in ast.walk(item):
                        if (isinstance(call, ast.Call)
                                and isinstance(call.func, ast.Attribute)
                                and call.func.attr == "_dispatch"):
                            self.assertGreaterEqual(len(call.args), 3, item.name)
                            action_node = call.args[1]
                            self.assertIsInstance(action_node, ast.Constant, item.name)
                            dispatched[item.name] = action_node.value

        self.assertEqual(dispatched, {
            "CreateDisplayUnattended": "create",
            "GetCapabilities": "capability",
            "GetStatus": "status",
            "CreateDisplay": "create",
            "CreateNamedDisplay": "create-named",
            "DestroyNamedDisplay": "destroy-named",
            "ListNamedDisplays": "list-named",
            "DestroyDisplay": "destroy",
            "DestroyAll": "destroy-all",
        })
        for method_name, action in dispatched.items():
            action_id = ACTION_PREFIX + action
            with self.subTest(method=method_name, action_id=action_id):
                self.assertIn(action_id, policy_actions)
                if action.endswith("-named"):
                    self.assertEqual(policy_actions[action_id].findtext("defaults/allow_any"), "no")
                    self.assertEqual(policy_actions[action_id].findtext("defaults/allow_inactive"), "no")


if __name__ == "__main__":
    unittest.main()
