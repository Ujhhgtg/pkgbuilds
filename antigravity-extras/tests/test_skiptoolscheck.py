import hashlib
import importlib.util
import itertools
import mmap
import os
import runpy
import shutil
import struct
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH = runpy.run_path(str(ROOT / "skiptoolscheck-patch.py"))
BINARIES = [Path(p) for p in os.environ.get(
    "ANTIGRAVITY_TEST_SERVER", "/opt/Antigravity/resources/bin/language_server").split(os.pathsep)]
MODES = ("off", "first", "second")


def apply(binary, mode):
    for offset, data in PATCH["plan"](binary, mode):
        binary.seek(offset)
        binary.write(data)
    binary.flush()


def discover(binary):
    with mmap.mmap(binary.fileno(), 0, access=mmap.ACCESS_READ) as contents:
        return PATCH["discover"](contents)[1]


def digest(binary):
    binary.seek(0)
    value = hashlib.sha256()
    while chunk := binary.read(1024 * 1024):
        value.update(chunk)
    return value.digest()


@contextmanager
def stock_copy(path):
    with tempfile.TemporaryFile() as staged, path.open("rb") as original:
        shutil.copyfileobj(original, staged)
        staged.flush()
        # The installed fixture may already carry the previous patch.
        apply(staged, "off")
        yield staged


class ConfigTests(unittest.TestCase):
    def test_modes_saved_and_on_rejected(self):
        app = runpy.run_path(str(ROOT / "antigravity-extras"))
        namespace = app["read_config"].__globals__
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "extras.conf"
            namespace["CONFIG"] = config
            config.write_text("cap=750k\n")
            self.assertEqual(app["read_config"]()["skiptoolscheck"], "off")
            for mode in MODES:
                config.write_text(f"cap=750k\nskiptoolscheck={mode}\n")
                settings = app["read_config"]()
                app["save_config"](settings)
                self.assertEqual(app["read_config"]()["skiptoolscheck"], mode)
            config.write_text("cap=750k\nskiptoolscheck=on\n")
            with self.assertRaisesRegex(ValueError, "off, first, or second"):
                app["read_config"]()


@unittest.skipUnless(all(p.is_file() for p in BINARIES), "requires language_server fixtures")
class BinaryTests(unittest.TestCase):
    def test_all_mode_transitions_and_exact_restore(self):
        for path in BINARIES:
            with self.subTest(binary=path), stock_copy(path) as staged:
                baseline = digest(staged)
                for before, after in itertools.product(MODES, repeat=2):
                    apply(staged, before)
                    apply(staged, after)
                    self.assertEqual(PATCH["plan"](staged, after), [])
                apply(staged, "off")
                self.assertEqual(digest(staged), baseline)

    def test_partial_hooks_and_payloads_are_rejected(self):
        for path in BINARIES:
            for active in ("first", "second"):
                for part in (0, 1):
                    with self.subTest(binary=path, active=active, part=part), stock_copy(path) as staged:
                        edits = PATCH["plan"](staged, active)
                        self.assertEqual(len(edits), 2)
                        offset, data = edits[part]
                        staged.seek(offset)
                        staged.write(data)
                        staged.flush()
                        for mode in MODES:
                            with self.assertRaises(PATCH["UnsupportedBuild"]):
                                PATCH["plan"](staged, mode)

    def test_changed_receiver_layout_is_rejected(self):
        for path in BINARIES:
            with stock_copy(path) as staged:
                layout = discover(staged)
                for name in ("first", "second"):
                    site = layout[name]
                    store = next(i for i in site["instructions"]
                                 if PATCH["move"](i, "rsp", "rax", site["receiver"]))
                    # Modify the saved receiver, leaving the code decodable.
                    with mmap.mmap(staged.fileno(), 0, access=mmap.ACCESS_READ) as contents:
                        image = PATCH["Image"](contents)
                        offset = image.offset(store.address, store.size)
                    staged.seek(offset)
                    original = staged.read(store.size)
                    corrupted = original[:-4] + struct.pack("<i", site["receiver"] + 8)
                    staged.seek(offset)
                    staged.write(corrupted)
                    staged.flush()
                    with self.assertRaises(PATCH["UnsupportedBuild"]):
                        PATCH["plan"](staged, name)
                    staged.seek(offset)
                    staged.write(original)
                    staged.flush()

    def test_result_type_change_is_rejected(self):
        for path in BINARIES:
            with stock_copy(path) as staged:
                layout = discover(staged)
                with mmap.mmap(staged.fileno(), 0, access=mmap.ACCESS_READ) as contents:
                    image = PATCH["Image"](contents)
                    address = layout["second"]["type_address"]
                    offset = image.offset(address + 23)
                staged.seek(offset)
                staged.write(b"\x18")  # Change Go kind from struct to string.
                staged.flush()
                with self.assertRaises(PATCH["UnsupportedBuild"]):
                    PATCH["plan"](staged, "second")

    def test_diverging_request_paths_are_rejected(self):
        checked = 0
        for path in BINARIES:
            with stock_copy(path) as staged:
                layout = discover(staged)
                site = layout["second"]
                branches = [i for i in site["instructions"]
                            if PATCH["direct"](i, "jmp") == site["continuation"] and i.size == 5]
                if not branches:
                    continue
                branch = branches[0]
                with mmap.mmap(staged.fileno(), 0, access=mmap.ACCESS_READ) as contents:
                    offset = PATCH["Image"](contents).offset(branch.address, branch.size)
                staged.seek(offset)
                staged.write(PATCH["jump"](branch.address, site["continuation"] + len(site["original"])))
                staged.flush()
                with self.assertRaisesRegex(PATCH["UnsupportedBuild"], "shared model request continuation"):
                    PATCH["plan"](staged, "second")
                checked += 1
        if not checked:
            self.skipTest("fixtures contain no alternate model request path")

    def test_equivalent_nop_encoding_needs_no_build_entry(self):
        replacements = {
            b"\x0f\x1f\x00": b"\x0f\x1f\x01",          # nop [rcx] instead of nop [rax].
            b"\x0f\x1f\x40\x00": b"\x0f\x1f\x41\x00",  # nop [rcx+0] instead of nop [rax+0].
            b"\x0f\x1f\x84\x00\x00\x00\x00\x00": b"\x0f\x1f\x84\x01\x00\x00\x00\x00",
        }
        for path in BINARIES:
            with stock_copy(path) as staged:
                layout = discover(staged)
                nop = next(i for i in layout["second"]["instructions"] if bytes(i.bytes) in replacements)
                with mmap.mmap(staged.fileno(), 0, access=mmap.ACCESS_READ) as contents:
                    offset = PATCH["Image"](contents).offset(nop.address, nop.size)
                staged.seek(offset)
                staged.write(replacements[bytes(nop.bytes)])
                staged.flush()
                baseline = digest(staged)
                for mode in ("first", "second", "off"):
                    apply(staged, mode)
                self.assertEqual(digest(staged), baseline)

    def test_old_on_value_is_rejected(self):
        with BINARIES[0].open("rb") as original, self.assertRaises(ValueError):
            PATCH["plan"](original, "on")


@unittest.skipUnless(importlib.util.find_spec("unicorn") and all(p.is_file() for p in BINARIES),
                     "requires unicorn and language_server fixtures")
class ExecutionTests(unittest.TestCase):
    def run_trampoline(self, name, failed, mode, layout):
        from unicorn import UC_ARCH_X86, UC_MODE_64, Uc
        from unicorn.x86_const import (
            UC_X86_REG_RAX,
            UC_X86_REG_RBP,
            UC_X86_REG_RBX,
            UC_X86_REG_RCX,
            UC_X86_REG_RDX,
            UC_X86_REG_RSP,
        )
        machine = Uc(UC_ARCH_X86, UC_MODE_64)
        cave, site = layout["cave"], layout[mode]
        first = mode == "first"
        target = b"agy_tool_safety" if first else b"sir_flash_lite"
        continuation = site["continuation"]
        resume = continuation + len(site["original"])
        for address in {cave & ~4095, continuation & ~4095}:
            machine.mem_map(address, 8192)
        machine.mem_map(0x100000, 0x10000)
        stack, receiver, result, text, returned = 0x102000, 0x104000, 0x105000, 0x106000, 0x107000
        machine.mem_write(cave, PATCH["payloads"](layout)[mode])
        # Exercise the actual hook as well as the trampoline.
        machine.mem_write(continuation, PATCH["jump"](continuation, cave).ljust(len(site["original"]), b"\x90"))
        machine.mem_write(receiver, struct.pack("<QQ", text, len(name)))
        machine.mem_write(text, name)
        fields = layout["fields"]
        flag, confidence, severity = (fields[n][0] for n in ("Triggered", "Confidence", "Severity"))
        machine.mem_write(result, b"\0" * 256)
        machine.mem_write(result + flag, b"\x01")
        machine.mem_write(result + confidence, struct.pack("<d", 0.25))
        machine.mem_write(result + severity, struct.pack("<d", 0.9))
        if first:
            context, = struct.unpack_from("<I", site["original"], 4)
            machine.mem_write(stack + context, struct.pack("<Q", 0x108000))
        machine.mem_write(stack + site["receiver"], struct.pack("<Q", receiver))
        machine.mem_write(stack + site["result"], struct.pack("<Q", result))
        machine.mem_write(stack + site["frame"], struct.pack("<QQ", 0x1234, returned))
        initial = {UC_X86_REG_RAX: result if first else 0x55, UC_X86_REG_RBX: 0x66 if failed else 0,
                   UC_X86_REG_RCX: receiver if first else (0x77 if failed else 0),
                   UC_X86_REG_RSP: stack, UC_X86_REG_RBP: stack + site["frame"]}
        for register, value in initial.items():
            machine.reg_write(register, value)
        machine.emu_start(continuation, returned if name == target else resume, count=100)
        if name == target:
            self.assertEqual(machine.reg_read(UC_X86_REG_RAX), result)
            self.assertEqual(machine.reg_read(UC_X86_REG_RBX), 0)
            self.assertEqual(machine.reg_read(UC_X86_REG_RCX), 0)
            self.assertEqual(machine.reg_read(UC_X86_REG_RBP), 0x1234)
            self.assertEqual(machine.reg_read(UC_X86_REG_RSP), stack + site["frame"] + 16)
            self.assertEqual(machine.mem_read(result + flag, 1), b"\0")
            self.assertEqual(struct.unpack("<d", machine.mem_read(result + confidence, 8))[0], 1.0)
            self.assertEqual(struct.unpack("<d", machine.mem_read(result + severity, 8))[0], 0.0)
        else:
            for register, value in initial.items():
                self.assertEqual(machine.reg_read(register), value)
            self.assertEqual(machine.reg_read(UC_X86_REG_RDX), 0x108000 if first else result)
            self.assertEqual(machine.mem_read(result + flag, 1), b"\x01")
            self.assertEqual(struct.unpack("<d", machine.mem_read(result + severity, 8))[0], 0.9)

    def test_exact_monitor_match_and_error_handling(self):
        for path in BINARIES:
            with path.open("rb") as source:
                layout = discover(source)
            for name in (b"sir_flash_lite", b"sir_flash_litx", b"sir_flash_lite_extra",
                         b"xir_flash_lite", b"severe_internal_risks_agy", b"", b"x"):
                for failed in (False, True):
                    with self.subTest(name=name, failed=failed, binary=path):
                        self.run_trampoline(name, failed, "second", layout)

    def test_first_skips_local_heuristic_only_for_exact_monitor(self):
        for path in BINARIES:
            with path.open("rb") as source:
                layout = discover(source)
            for name in (b"agy_tool_safety", b"agy_tool_safetx", b"agy_tool_safety_extra",
                         b"xgy_tool_safety", b"sir_flash_lite", b"", b"x"):
                with self.subTest(name=name, binary=path):
                    self.run_trampoline(name, False, "first", layout)


if __name__ == "__main__":
    unittest.main()
