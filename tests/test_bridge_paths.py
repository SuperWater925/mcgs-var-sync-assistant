"""Exercise all discovery routes using only disposable source trees."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import os

from engine import bridge_paths
from engine.adapters.hmi import mcgs_stu_bridge, stu_daemon
from engine.adapters.hmi.mcgs_stu import StuBridge
from engine.adapters.hmi.mcgs_stu_cleanup import McgsStuCleanupBridge
from engine.adapters.hmi.mcgs_stu_freetag import McgsStuFreeTagBridge
from engine.adapters.plc import inovance_ifa, simaticml
from engine.adapters.plc.tia_daemon import TiaDaemonClient
from engine.adapters.plc.tia_portal import TiaPortalAdapter
from tests.external_samples import sample


class BridgeDiscovery(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.installed = self.home / ".codex/skills/mcgs-engineering"
        self.vendor = self.root / "repo/bridges/mcgs-engineering"
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("MCGS_ENGINEERING_ROOT", None)
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.object(bridge_paths, "__file__", str(self.root / "repo/engine/bridge_paths.py")))
        self.addCleanup(simaticml._load_skill.cache_clear)
        self.addCleanup(inovance_ifa._load_inoapp.cache_clear)

    def source(self, root):
        scripts = root / "scripts"
        scripts.mkdir(parents=True)
        (root / "run.ps1").touch()
        (scripts / "tia_manifest_model.py").write_text("location = __file__", encoding="utf8")
        (scripts / "plc_export_tia_tags.py").write_text("from tia_manifest_model import location", encoding="utf8")
        (scripts / "plc_export_tags.py").write_text("def load_model_from_inoapp(): return __file__", encoding="utf8")

    def assert_same_tree(self, root):
        self.assertEqual(mcgs_stu_bridge._skill_root(), root)
        self.assertEqual(StuBridge.SCRIPT, root / "run.ps1")
        self.assertEqual(McgsStuFreeTagBridge(work_root=self.root).skill, root)
        self.assertEqual(McgsStuCleanupBridge(work_root=self.root).skill, root)
        self.assertEqual(inovance_ifa.InovanceIfaAdapter().script, root / "scripts/plc_export_tags.py")
        self.assertEqual(Path(inovance_ifa._inoapp_loader()()), root / "scripts/plc_export_tags.py")
        self.assertEqual(Path(simaticml._skill()[1].location), root / "scripts/tia_manifest_model.py")
        with patch.object(stu_daemon, "_get") as get:
            stu_daemon.warm_stu()
            get.assert_called_once_with(root / "run.ps1")
        self.assertFalse(list(root.rglob("*.pyc")))

    def test_checkout_installed_and_explicit_precedence_without_cached_mix(self):
        self.source(self.vendor)
        self.assert_same_tree(self.vendor)
        self.source(self.installed)
        self.assert_same_tree(self.installed)
        explicit = self.root / "外部 bridge"
        self.source(explicit)
        os.environ["MCGS_ENGINEERING_ROOT"] = str(explicit)
        self.assert_same_tree(explicit)
        self.assertEqual(bridge_paths.bridge_root(self.vendor), self.vendor)

    def test_incomplete_override_never_leaks_into_a_different_release(self):
        self.source(self.vendor)
        os.environ["MCGS_ENGINEERING_ROOT"] = str(self.root / "missing")
        with self.assertRaises(FileNotFoundError):
            simaticml._skill()
        self.assertEqual(StuBridge.SCRIPT.parent, self.root / "missing")

    def test_no_external_inputs_no_sample_or_collector_probe(self):
        os.environ.pop("PLCMCGSSYNC_TEST_STU_PROJECT", None)
        self.assertFalse(sample("STU_PROJECT").exists())
        with patch("engine.adapters.plc.tia_daemon._default_collector", side_effect=AssertionError), \
             patch("engine.adapters.plc.tia_portal._default_collector", side_effect=AssertionError):
            with TiaDaemonClient() as daemon:
                TiaPortalAdapter(daemon=daemon)

    def test_vendor_locations_are_separate_from_the_source_tree(self):
        with patch.dict(os.environ, MCGS_STU_DRIVERS=str(self.root / "stu"),
                        MCGS_PRO_DRIVERS=str(self.root / "pro")):
            for family in ("stu", "pro"):
                self.assertEqual(bridge_paths.driver_directory("mcgs_" + family), self.root / family)
