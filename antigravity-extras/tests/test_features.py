import hashlib
import io
import itertools
import json
import os
import runpy
import shutil
import struct
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVERS = [Path(p) for p in os.environ.get(
    "ANTIGRAVITY_TEST_SERVER", "/opt/Antigravity/resources/bin/language_server").split(os.pathsep)]
ASAR = Path(os.environ.get("ANTIGRAVITY_TEST_ASAR", "/opt/Antigravity/resources/app.asar"))
ACCOUNTS = runpy.run_path(str(ROOT / "account-patch.py"))


def asar_files(source):
    _, header_size, _, json_size = struct.unpack_from("<4I", source)
    header = json.loads(source[16:16 + json_size])

    def visit(entries, prefix=""):
        for name, entry in entries.items():
            name = prefix + name
            if "files" in entry:
                yield from visit(entry["files"], name + "/")
            elif "offset" in entry:
                start = 8 + header_size + int(entry["offset"])
                yield name, entry, source[start:start + entry["size"]]

    return list(visit(header["files"]))


@unittest.skipUnless(all(path.is_file() for path in SERVERS), "requires language_server fixtures")
class FeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = runpy.run_path(str(ROOT / "antigravity-extras"))
        cls.app["renderer_script"].__globals__["STATS_SCRIPT"] = ROOT / "stats.js"
        cls.renderers = []
        for path in SERVERS:
            _, blob = cls.app["find_renderer_archive"](path.read_bytes())
            with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                script = archive.read("main.js")
            # Permit testing a previously installed renderer as well as stock files.
            script = ACCOUNTS["patch_renderer"](script, None)
            script = cls.app["renderer_script"](script, False)
            cls.renderers.append((path, blob, script))

    def test_cap_limits_idempotence_and_restore(self):
        for path in SERVERS:
            with self.subTest(server=path), path.open("rb") as source, tempfile.TemporaryFile() as staged:
                shutil.copyfileobj(source, staged)
                staged.flush()

                def apply(cap):
                    offsets, _ = self.app["read_clamp"](staged)
                    edits = [(offset, struct.pack("<i", cap or self.app["ORIGINAL_CAP"])) for offset in offsets]
                    edits += self.app["plan_profile_limits"](staged, cap)
                    edits += self.app["plan_runtime_profile_limit"](staged, cap)
                    for offset, data in edits:
                        staged.seek(offset)
                        staged.write(data)
                    staged.flush()

                apply(None)
                staged.seek(0)
                baseline = hashlib.file_digest(staged, "sha256").digest()
                for cap in (750000, 600000, 512000, 1, 2147483647):
                    apply(cap)
                    self.assertEqual(self.app["read_clamp"](staged)[1], cap)
                    self.assertEqual(self.app["plan_profile_limits"](staged, cap), [])
                    self.assertEqual(self.app["plan_runtime_profile_limit"](staged, cap), [])
                apply(None)
                staged.seek(0)
                self.assertEqual(hashlib.file_digest(staged, "sha256").digest(), baseline)

    def test_renderer_feature_combinations_and_restore(self):
        payload = (ROOT / "accounts.js").read_bytes()
        for path, blob, stock in self.renderers:
            current = stock
            for stats, accounts in itertools.product((False, True), repeat=2):
                with self.subTest(server=path, stats=stats, accounts=accounts):
                    current = self.app["renderer_script"](current, stats)
                    current = ACCOUNTS["patch_renderer"](current, payload if accounts else None)
                    self.assertEqual(self.app["renderer_script"](current, stats), current)
                    self.assertEqual(ACCOUNTS["patch_renderer"](current, payload if accounts else None), current)
                    packed = self.app["repack_renderer"](blob, current)
                    self.assertEqual(len(packed), len(blob))
                    with zipfile.ZipFile(io.BytesIO(blob)) as original, zipfile.ZipFile(io.BytesIO(packed)) as patched:
                        self.assertEqual(patched.read("main.js"), current)
                        for name in original.namelist():
                            if name != "main.js":
                                self.assertEqual(patched.read(name), original.read(name))
                    if shutil.which("node"):
                        subprocess.run(["node", "--check"], input=current, capture_output=True, check=True)
            current = ACCOUNTS["patch_renderer"](current, None)
            self.assertEqual(self.app["renderer_script"](current, False), stock)

    def test_account_anchors_fail_on_ambiguity(self):
        for path, _, stock in self.renderers:
            with self.subTest(server=path), self.assertRaisesRegex(ValueError, "Account page"):
                ACCOUNTS["patch_renderer"](stock + stock, b"payload")

    def test_host_patch_integrity_and_restore(self):
        if not ASAR.is_file():
            self.skipTest("requires app.asar fixture")
        stock = ACCOUNTS["patch_asar"](ASAR.read_bytes(), None)
        payload = (ROOT / "account-host.js").read_bytes()
        patched = ACCOUNTS["patch_asar"](stock, payload)
        self.assertEqual(ACCOUNTS["patch_asar"](patched, payload), patched)
        self.assertEqual(ACCOUNTS["patch_asar"](patched, None), stock)
        originals = {name: data for name, _, data in asar_files(stock)}
        for name, entry, data in asar_files(patched):
            if name in ("dist/main.js", "dist/preload.js"):
                self.assertTrue(data.endswith(ACCOUNTS["PAYLOAD_START"] + payload + ACCOUNTS["PAYLOAD_END"]))
                if shutil.which("node"):
                    subprocess.run(["node", "--check"], input=data, capture_output=True, check=True)
            else:
                self.assertEqual(data, originals[name])
            if integrity := entry.get("integrity"):
                self.assertEqual(integrity["hash"], hashlib.sha256(data).hexdigest())
                size = integrity["blockSize"]
                self.assertEqual(integrity["blocks"], [hashlib.sha256(data[i:i + size]).hexdigest()
                                                       for i in range(0, len(data), size)])

    def test_apply_and_restore_on_copied_installation(self):
        if not ASAR.is_file():
            self.skipTest("requires app.asar fixture")
        with tempfile.TemporaryDirectory() as folder:
            server, asar = Path(folder) / "language_server", Path(folder) / "app.asar"
            shutil.copyfile(SERVERS[0], server)
            shutil.copyfile(ASAR, asar)
            app = runpy.run_path(str(ROOT / "antigravity-extras"))
            app["apply_settings"].__globals__.update(SERVER=server, ASAR=asar,
                                                    STATS_SCRIPT=ROOT / "stats.js", ACCOUNT_RESOURCES=ROOT)
            app["apply_settings"](None, False, False, restoring=True)
            baseline = (server.read_bytes(), asar.read_bytes())
            offset, blob = self.app["find_renderer_archive"](baseline[0])
            app["apply_settings"](750000, True, True)
            active = (server.read_bytes(), asar.read_bytes())
            self.assertNotEqual(active[0], baseline[0])
            self.assertNotEqual(active[1], baseline[1])
            app["apply_settings"](750000, True, True)
            self.assertEqual(hashlib.sha256(server.read_bytes()).digest(), hashlib.sha256(active[0]).digest())
            self.assertEqual(hashlib.sha256(asar.read_bytes()).digest(), hashlib.sha256(active[1]).digest())
            app["apply_settings"](None, False, False, restoring=True)
            restored = server.read_bytes()
            # Recompression need not reproduce upstream's ZIP encoding.
            self.assertEqual(hashlib.sha256(restored[:offset]).digest(), hashlib.sha256(baseline[0][:offset]).digest())
            end = offset + len(blob)
            self.assertEqual(hashlib.sha256(restored[end:]).digest(), hashlib.sha256(baseline[0][end:]).digest())
            _, restored_blob = self.app["find_renderer_archive"](restored)
            with zipfile.ZipFile(io.BytesIO(blob)) as before, zipfile.ZipFile(io.BytesIO(restored_blob)) as after:
                self.assertEqual({name: hashlib.sha256(before.read(name)).digest() for name in before.namelist()},
                                 {name: hashlib.sha256(after.read(name)).digest() for name in after.namelist()})
            self.assertEqual(hashlib.sha256(asar.read_bytes()).digest(), hashlib.sha256(baseline[1]).digest())


if __name__ == "__main__":
    unittest.main()
