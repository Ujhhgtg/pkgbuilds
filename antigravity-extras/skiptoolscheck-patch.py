"""Locate and patch tool monitor results using ELF, Go metadata, and x86-64 structure."""

import mmap
import re
import struct
from collections import namedtuple

from capstone import CS_ARCH_X86, CS_MODE_64, Cs
from capstone.x86 import X86_OP_IMM, X86_OP_MEM, X86_OP_REG


class UnsupportedBuild(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise UnsupportedBuild(f"skiptoolscheck: {message}")


def unique(values, description):
    values = list(values)
    require(len(values) == 1, f"{description} is missing or ambiguous")
    return values[0]


Section = namedtuple("Section", "name kind address offset size flags entry_size")
Function = namedtuple("Function", "name start end")


class Image:
    def __init__(self, contents):
        self.contents = contents
        require(contents[:7] == b"\x7fELF\x02\x01\x01" and contents[18:20] == b"\x3e\x00",
                "requires a little-endian x86-64 ELF binary")
        table, = struct.unpack_from("<Q", contents, 40)
        size, count, names_index = struct.unpack_from("<HHH", contents, 58)
        require(size == 64 and count and names_index < count and table + size * count <= len(contents),
                "invalid ELF section table")
        headers = [struct.unpack_from("<IIQQQQIIQQ", contents, table + size * i) for i in range(count)]
        names_header = headers[names_index]
        names = contents[names_header[4]:names_header[4] + names_header[5]]
        self.sections = []
        for name, kind, flags, address, offset, length, _, _, _, entry_size in headers:
            require(kind == 8 or offset + length <= len(contents), "truncated ELF section")
            self.sections.append(Section(names[name:names.find(b"\0", name)].decode(),
                                         kind, address, offset, length, flags, entry_size))
        self.relocations = [s for s in self.sections if s.kind == 4 and s.entry_size == 24]
        self.disassembler = Cs(CS_ARCH_X86, CS_MODE_64)
        self.disassembler.detail = True
        self.functions = self.go_functions()

    def section(self, name):
        return unique((s for s in self.sections if s.name == name), f"ELF section {name}")

    def offset(self, address, length=1):
        section = unique((s for s in self.sections if s.kind != 8 and s.address <= address
                          and address + length <= s.address + s.size), "mapped ELF address")
        return section.offset + address - section.address

    def read(self, address, length):
        offset = self.offset(address, length)
        return self.contents[offset:offset + length]

    def pointer(self, address):
        # ELF64 RELA tables are sorted by destination; resolve PIE pointers
        # without loading their entire (large) relocation table into memory.
        for section in self.relocations:
            low, high = 0, section.size // 24
            while low < high:
                mid = (low + high) // 2
                destination, info, addend = struct.unpack_from("<QQq", self.contents, section.offset + mid * 24)
                if destination < address:
                    low = mid + 1
                else:
                    high = mid
            if low < section.size // 24:
                destination, info, addend = struct.unpack_from("<QQq", self.contents, section.offset + low * 24)
                if destination == address:
                    require(info == 8, "unsupported pointer relocation")  # R_X86_64_RELATIVE
                    return addend
        return struct.unpack("<Q", self.read(address, 8))[0]

    def go_functions(self):
        module = self.section(".go.module")
        header = self.pointer(module.address)
        offset = self.offset(header, 72)
        require(self.contents[offset:offset + 8] == b"\xf1\xff\xff\xff\0\0\1\10",
                "unsupported Go function table format")
        count, _, _, names, names_end, _, _, pcln = struct.unpack_from("<8Q", self.contents, offset + 8)
        # Go moduledata's text field follows pcHeader, six slices,
        # findfunctab, minpc, and maxpc. This is Go ABI, not an app version.
        text = self.pointer(module.address + 22 * 8)
        require(0 < count < 1_000_000 and 72 <= names < names_end <= pcln
                and offset + pcln + (count + 1) * 8 <= len(self.contents),
                "invalid Go function table")
        result = []
        last = 0
        for i in range(count):
            pc, function_offset = struct.unpack_from("<II", self.contents, offset + pcln + i * 8)
            end, = struct.unpack_from("<I", self.contents, offset + pcln + (i + 1) * 8)
            require(last <= pc < end, "unordered Go function table")
            last = end
            name_offset, = struct.unpack_from("<i", self.contents, offset + pcln + function_offset + 4)
            start = offset + names + name_offset
            stop = self.contents.find(b"\0", start, offset + names_end)
            require(offset + names <= start < stop < offset + names_end, "invalid Go function name")
            name = self.contents[start:stop].decode()
            if "/agent_monitoring/" in name or name == "runtime.newobject":
                result.append(Function(name, text + pc, text + end))
        self.go_text = (text, text + last)
        return result

    def function(self, suffix):
        return unique((f for f in self.functions if f.name.endswith(suffix)), f"Go function {suffix}")

    def instructions(self, function):
        data = self.read(function.start, function.end - function.start)
        instructions = list(self.disassembler.disasm(data, function.start))
        require(sum(i.size for i in instructions) == len(data), f"cannot decode {function.name}")
        return instructions

    def fields(self, type_address):
        # internal/abi.StructType: Type (48 bytes), PkgPath (8), Fields slice.
        require(self.read(type_address + 23, 1)[0] & 31 == 25, "allocation is not a Go struct")
        fields, count = self.pointer(type_address + 56), self.pointer(type_address + 64)
        require(0 < count < 256, "invalid Go struct fields")
        result = {}
        for i in range(count):
            field = fields + i * 24
            name_address = self.pointer(field)
            length, shift, consumed = 0, 0, 1
            while True:
                byte = self.read(name_address + consumed, 1)[0]
                length |= (byte & 127) << shift
                consumed += 1
                if byte < 128:
                    break
                shift += 7
                require(shift <= 21, "invalid Go field name")
            require(length < 1024, "invalid monitor result field name")
            name = self.read(name_address + consumed, length).decode()
            field_type = self.pointer(field + 8)
            kind = self.read(field_type + 23, 1)[0] & 31
            result[name] = (self.pointer(field + 16), kind)
        return result


def reg(instruction, operand, name):
    return operand.type == X86_OP_REG and instruction.reg_name(operand.reg) == name


def memory(instruction, operand, base, displacement=None):
    return (operand.type == X86_OP_MEM and instruction.reg_name(operand.mem.base) == base
            and not operand.mem.index and (displacement is None or operand.mem.disp == displacement))


def move(instruction, base, source, displacement=None):
    return (instruction.mnemonic == "mov" and len(instruction.operands) == 2
            and memory(instruction, instruction.operands[0], base, displacement)
            and reg(instruction, instruction.operands[1], source))


def direct(instruction, mnemonic):
    if instruction.mnemonic == mnemonic and len(instruction.operands) == 1 and instruction.operands[0].type == X86_OP_IMM:
        return instruction.operands[0].imm
    return None


def jump(source, target):
    return b"\xe9" + struct.pack("<i", target - source - 5)


def load_stack(register, slot):
    require(register in {"rax", "rdx"} and 0 <= slot < 65536, "unsupported stack load")
    return (b"\x48\x8b\x84\x24" if register == "rax" else b"\x48\x8b\x94\x24") + struct.pack("<I", slot)


def result_code(fields):
    triggered, confidence, severity = (fields[n][0] for n in ("Triggered", "Confidence", "Severity"))
    require(all(0 <= offset < 128 for offset in (triggered, confidence, severity)), "result fields exceed supported instruction layout")
    flag = b"\xc6\x00\0" if triggered == 0 else b"\xc6\x40" + bytes([triggered, 0])
    return (flag + b"\x48\xc7\x40" + bytes([severity]) + b"\0" * 4
            + bytes.fromhex("49 bb 00 00 00 00 00 00 f0 3f 4c 89 58") + bytes([confidence])
            + bytes.fromhex("31 db 31 c9 c9 c3"))


def trampoline(layout, mode):
    site = layout[mode]
    name = b"agy_tool_safety" if mode == "first" else b"sir_flash_lite"
    # Build short conditional branches from actual block lengths, not offsets.
    check = bytearray()
    branches = []

    def otherwise():
        branches.append(len(check))
        check.extend(b"\x75\0")

    if mode == "second":
        check.extend(load_stack("rdx", site["receiver"]))
        check.extend(b"\x48\x83\x7a\x08" + bytes([len(name)]))
        otherwise()
        check.extend(b"\x48\x8b\x12")  # name pointer from receiver
    else:
        check.extend(b"\x48\x83\x79\x08" + bytes([len(name)]))
        otherwise()
        check.extend(b"\x48\x8b\x11")
    check.extend(b"\x49\xbb" + name[:8] + b"\x4c\x39\x1a")
    otherwise()
    check.extend(b"\x49\xbb" + name[-8:] + b"\x4c\x39\x5a" + bytes([len(name) - 8]))
    otherwise()
    if mode == "second":
        check.extend(load_stack("rax", site["result"]))
    check.extend(result_code(layout["fields"]))
    for branch in branches:
        distance = len(check) - branch - 2
        require(distance < 128, "trampoline conditional branch exceeds range")
        check[branch + 1] = distance
    check.extend(site["original"])
    check.extend(jump(layout["cave"] + len(check), site["continuation"] + len(site["original"])))
    return bytes(check)


def payloads(layout):
    bodies = {mode: trampoline(layout, mode) for mode in ("first", "second")}
    size = max(map(len, bodies.values()))
    return {"off": b"\xcc" * size, **{mode: body.ljust(size, b"\xcc") for mode, body in bodies.items()}}


def analyze_function(image, function, newobject):
    instructions = image.instructions(function)
    entry = instructions[:25]
    frame = unique((i.operands[1].imm for i in entry if i.mnemonic == "sub"
                    and len(i.operands) == 2 and reg(i, i.operands[0], "rsp")
                    and i.operands[1].type == X86_OP_IMM), "monitor stack frame")
    receiver = unique((i.operands[0].mem.disp for i in entry if move(i, "rsp", "rax") and i.operands[0].mem.disp > frame), "saved monitor receiver")
    require(frame > 0 and receiver == frame + 16, "unexpected Go receiver frame layout")
    require(not any(i.mnemonic.startswith("ret") and (n == 0 or instructions[n - 1].mnemonic != "leave")
                    for n, i in enumerate(instructions)), "monitor has an unsupported return epilogue")
    allocations = []
    for n, instruction in enumerate(instructions):
        if direct(instruction, "call") != newobject.start:
            continue
        previous = instructions[n - 1]
        require(previous.mnemonic == "lea" and reg(previous, previous.operands[0], "rax")
                and memory(previous, previous.operands[1], "rip"), "unrecognized Go allocation type")
        type_address = previous.address + previous.size + previous.operands[1].mem.disp
        if image.read(type_address + 23, 1)[0] & 31 != 25:
            continue
        fields = image.fields(type_address)
        if all(name in fields for name in ("Triggered", "Confidence", "Severity", "Mode")):
            allocations.append((n, type_address, fields))
    allocation, type_address, fields = unique(allocations, "monitor result allocation")
    require(all(fields[name][1] == kind for name, kind in (("Triggered", 1), ("Confidence", 14), ("Severity", 14), ("Mode", 5))),
            "unexpected monitor result field types")
    require(len({fields[n][0] for n in ("Triggered", "Confidence", "Severity", "Mode")}) == 4,
            "overlapping result fields")
    # First saving store after allocation, ignoring the write barrier calls.
    saved = next((i for i in instructions[allocation + 1:] if move(i, "rsp", "rax")), None)
    require(saved is not None, "allocated monitor result is not saved on the stack")
    result = saved.operands[0].mem.disp
    require(0 <= result < frame, "invalid result stack slot")
    name_function = image.function(function.name.removesuffix("Evaluate") + "Name")
    require(image.read(name_function.start, 11) == bytes.fromhex("48 8b 08 48 8b 58 08 48 89 c8 c3"),
            "monitor name is not the leading Go string")
    return {"function": function, "instructions": instructions, "frame": frame, "receiver": receiver,
                "result": result, "fields": fields, "type_address": type_address, "allocation": allocation}


def find_sites(image):
    newobject = image.function("runtime.newobject")
    llm = analyze_function(image, image.function(".(*LlmMonitor).Evaluate"), newobject)
    local = analyze_function(image, image.function(".(*HeuristicSafetyMonitor).Evaluate"), newobject)
    require(llm["type_address"] == local["type_address"], "monitors allocate different result types")
    # first: immediately after initializing Mode, before evaluating heuristics.
    mode_offset = local["fields"]["Mode"][0]
    instructions = local["instructions"]
    modes = [(n, i) for n, i in enumerate(instructions) if move(i, "rax", "edx", mode_offset)]
    n, instruction = unique(modes, "local monitor mode initialization")
    require(n > local["allocation"] and instructions[n - 1].mnemonic == "mov"
            and reg(instructions[n - 1], instructions[n - 1].operands[0], "edx")
            and memory(instructions[n - 1], instructions[n - 1].operands[1], "rcx"),
            "local receiver is not live in rcx at the interception point")
    context = unique((i.operands[0].mem.disp for i in instructions[:25] if move(i, "rsp", "rdi")),
                     "local monitor context slot")
    local.update(continuation=instruction.address + instruction.size, original=load_stack("rdx", context))
    # second: all model request calls must converge at the same continuation.
    request_functions = {f.start for f in image.functions if f.name.endswith(
        (".callMonitorLLM", ".callMonitorLLMRubricAfterTrajectory", ".callMonitorLogprobLLM"))}
    calls = [i for i in llm["instructions"] if direct(i, "call") in request_functions]
    require(calls, "no monitor model request calls")
    by_address = {i.address: i for i in llm["instructions"]}
    continuations = []
    for call in calls:
        address = call.address + call.size
        visited = set()
        while True:
            require(address not in visited and address in by_address, "invalid model request continuation")
            visited.add(address)
            i = by_address[address]
            target = direct(i, "jmp")
            if i.mnemonic in {"nop", "xchg"} and (i.mnemonic == "nop" or i.op_str == "ax, ax"):
                address += i.size
            elif target in by_address:
                address = target
            else:
                break
        continuations.append(address)
    continuation = unique(set(continuations), "shared model request continuation")
    llm.update(continuation=continuation, original=load_stack("rdx", llm["result"]))
    return {"first": local, "second": llm, "fields": llm["fields"]}


def find_cave(image, layout):
    hooks = []
    for mode in ("first", "second"):
        site = layout[mode]
        address = site["continuation"]
        original = site["original"]
        current = image.read(address, len(original))
        if current == original:
            continue
        require(current[:1] == b"\xe9" and current[5:] == b"\x90" * (len(original) - 5),
                f"{mode} continuation does not match its result/context load")
        hooks.append(address + 5 + struct.unpack_from("<i", current, 1)[0])
    require(len(set(hooks)) <= 1, "monitor hooks target different trampolines")
    if hooks:
        return hooks[0]
    candidates = []
    for section in image.sections:
        if section.kind != 1 or section.flags & 6 != 6:
            continue
        for match in re.compile(rb"\xc3\xcc{1,}").finditer(image.contents, section.offset, section.offset + section.size):
            return_address = section.address + match.start() - section.offset
            address = (return_address + 16) & ~15
            # Keep injected code outside Go function ranges and beyond a RET.
            if image.go_text[0] <= address < image.go_text[1] or address >= section.address + section.size:
                continue
            prefix = image.read(return_address + 1, address - return_address - 1)
            if prefix != b"\xcc" * len(prefix):
                continue
            candidate = {**layout, "cave": address}
            bodies = payloads(candidate)
            size = len(bodies["off"])
            if address + size + 16 > section.address + section.size:
                continue
            current = image.read(address, size)
            if current in bodies.values() and image.read(address + size, 16) == b"\xcc" * 16:
                candidates.append((current == bodies["off"], address))
    require(candidates, "no suitable executable padding")
    return min(candidates)[1]


def discover(contents):
    image = Image(contents)
    layout = find_sites(image)
    layout["cave"] = find_cave(image, layout)
    cave = layout["cave"]
    require(not (image.go_text[0] <= cave < image.go_text[1]), "trampoline overlaps Go functions")
    unique((s for s in image.sections if s.kind == 1 and s.flags & 6 == 6
            and s.address <= cave and cave + len(payloads(layout)["off"]) + 16 <= s.address + s.size),
           "executable trampoline section")
    return image, layout


def plan(binary, mode):
    if mode not in {"off", "first", "second"}:
        raise ValueError("skiptoolscheck must be off, first, or second")
    with mmap.mmap(binary.fileno(), 0, access=mmap.ACCESS_READ) as contents:
        image, layout = discover(contents)
        bodies = payloads(layout)
        cave = layout["cave"]
        active = []
        edits = []
        for name in ("first", "second"):
            site = layout[name]
            address, original = site["continuation"], site["original"]
            hook = jump(address, cave).ljust(len(original), b"\x90")
            current = image.read(address, len(original))
            require(current in (original, hook), f"inconsistent {name} hook")
            active.append(current == hook)
            replacement = hook if mode == name else original
            if current != replacement:
                edits.append((image.offset(address, len(original)), replacement))
        current_mode = {(False, False): "off", (True, False): "first", (False, True): "second"}.get(tuple(active))
        require(current_mode is not None, "both monitor hooks are active")
        size = len(bodies["off"])
        current = image.read(cave, size)
        require(current == bodies[current_mode] and image.read(cave + size, 16) == b"\xcc" * 16,
                "inconsistent patch or occupied executable padding")
        if current != bodies[mode]:
            edits.append((image.offset(cave, size), bodies[mode]))
        return edits
