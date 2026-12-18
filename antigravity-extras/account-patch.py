import hashlib
import json
import re
import struct

IDENTIFIER = rb"[$A-Za-z_][$\w]*"
PAYLOAD_START = b"\n/* antigravity-extras accounts start */\n"
PAYLOAD_END = b"\n/* antigravity-extras accounts end */\n"
MOUNT_START = b"/* antigravity-extras account panel start */"
MOUNT_END = b"/* antigravity-extras account panel end */"
ACCOUNT_TITLE = (
    rb',\s*\{title:(?:"Account"|' + IDENTIFIER + rb')(?:,\s*titleAction:[\s\S]{1,800}?)?'
    + rb',\s*description:(?:"Manage your plan, credentials, and general preferences\."|' + IDENTIFIER + rb')\}'
    + rb',(?=\s*(?:' + IDENTIFIER + rb'&&)?' + IDENTIFIER + rb'\.createElement\(' + IDENTIFIER
    + rb',\s*\{title:(?:"General"|' + IDENTIFIER + rb')\},\s*' + IDENTIFIER + rb'\.createElement\('
    + IDENTIFIER + rb',\s*null,\s*' + IDENTIFIER + rb'\.createElement\("div",\s*\{id:"account-telemetry")'
)


def unique(pattern, source, label):
    matches = list(re.finditer(pattern, source))
    if len(matches) != 1:
        raise ValueError(f"account switcher {label} anchor is missing or ambiguous")
    return matches[0]


def unpatch(source, start, end):
    if start not in source and end not in source:
        return source
    match = unique(re.escape(start) + rb"(?s:.*?)" + re.escape(end), source, "previous patch")
    return source[:match.start()] + source[match.end():]


def patch_renderer(source, payload):
    source = unpatch(unpatch(source, PAYLOAD_START, PAYLOAD_END), MOUNT_START, MOUNT_END)
    if payload is None:
        return source
    title = unique(ACCOUNT_TITLE, source, "Account page")
    react = unique(rb"(?P<react>" + IDENTIFIER + rb")\.createElement\(" + IDENTIFIER + rb"$",
                   source[title.start() - 200:title.start()], "React binding")["react"]
    preceding = source[max(0, title.start() - 8000):title.start()]
    auth_hooks = [match["hook"] for match in re.finditer(
        rb"\bfunction (?P<hook>" + IDENTIFIER + rb")\(\)\{return " + IDENTIFIER
        + rb"\(\)\.core\.authService\}", source)]
    auth_expression = IDENTIFIER + rb"\(\)\.core\.authService"
    if auth_hooks:
        auth_expression += b"|(?:" + b"|".join(map(re.escape, auth_hooks)) + rb")\(\)"
    auth = unique(rb"(?<![$\w])(?P<auth>" + IDENTIFIER + rb")=(?:" + auth_expression + rb"),",
                  preceding, "authentication service")["auth"]
    account = unique(
        rb"(?<![$\w])(?P<user>" + IDENTIFIER + rb")=(?P<select>" + IDENTIFIER + rb")\(" + IDENTIFIER + rb"\),\s*"
        + rb"(?P<auth_state>" + IDENTIFIER + rb")=(?P=select)\(" + IDENTIFIER + rb"\),",
        preceding, "account store",
    )
    state_source = preceding[account.end():]
    state = unique(
        rb'(?P<state>' + IDENTIFIER + rb')=' + re.escape(account["auth_state"]) + rb'\?\.state\?\?"signedOut",'
        + rb'|\{authState:(?P<derived>' + IDENTIFIER + rb'),[^{}]{1,500}\}=' + IDENTIFIER
        + rb'\(' + re.escape(account["auth_state"]) + rb',' + re.escape(account["user"]) + rb'\?\.email\),',
        state_source, "authentication state",
    )
    gcp = unique(rb"(?P<gcp>" + IDENTIFIER + rb")=" + re.escape(account["auth_state"])
                 + rb"\?\.context\.isGcpTos\?\?!1,", state_source, "Google Cloud state")["gcp"]
    page = source[title.end():title.end() + 5000]
    element = re.escape(react + b".createElement(")
    layout = unique(element + rb"(?P<section>" + IDENTIFIER + rb'),\s*\{title:(?:"General"|' + IDENTIFIER + rb')\},\s*'
                    + element + rb"(?P<rows>" + IDENTIFIER + rb'),\s*null,\s*'
                    + element + rb'"div",\s*\{id:"account-telemetry"', page, "section layout")
    widgets = unique(element + rb"(?P<row>" + IDENTIFIER + rb'),\s*\{label:(?:"Email"|' + IDENTIFIER + rb"),\s*description:"
                     + rb'(?:' + IDENTIFIER + rb'\?(?:"Hidden"|' + IDENTIFIER + rb"):)?" + re.escape(account["user"])
                     + rb"\?\.email,\s*rightElement:[\s\S]{1,350}?"
                     + element + rb"(?P<button>" + IDENTIFIER + rb'),\s*\{variant:"secondary",\s*size:"sm"',
                     page, "account widgets")
    profile_refresh = unique(
        rb"\bfunction (?P<hook>" + IDENTIFIER + rb')\(\)\{var [^;]{1,360}?\.get\("models"\)\?\.geminiModelsOnly'
        + rb'.{1,600}?isDisposed:\(\)=>.{1,150}?,ifFetchFails:"keepStatus"',
        source, "profile refresh hook",
    )["hook"]
    mount = (MOUNT_START + react + b".createElement(antigravityExtrasAccountPanel,{react:" + react + b",auth:" + auth
             + b",useRefreshProfile:" + profile_refresh
             + b",currentEmail:" + account["user"] + b"?.email,authState:" + (state["state"] or state["derived"])
             + b",supported:!" + account["user"] + b"?.isAdc&&!" + gcp
             + b",Section:" + layout["section"] + b",Rows:" + layout["rows"]
             + b",Row:" + widgets["row"] + b",Button:" + widgets["button"] + b"})," + MOUNT_END)
    return source[:title.end()] + mount + source[title.end():] + PAYLOAD_START + payload + PAYLOAD_END


def patch_asar(source, payload):
    _, header_size, _, json_size = struct.unpack_from("<4I", source)
    header = json.loads(source[16:16 + json_size])
    start = 8 + header_size
    files = []

    def visit(entries):
        for entry in entries.values():
            if "files" in entry:
                visit(entry["files"])
            elif "offset" in entry:
                files.append(entry)

    visit(header["files"])
    dist = header["files"]["dist"]["files"]
    targets = (dist["main.js"], dist["preload.js"])
    contents = bytearray()
    changed = False
    previous_end = 0
    for entry in sorted(files, key=lambda item: (int(item["offset"]), item["size"])):
        offset, size = int(entry["offset"]), entry["size"]
        if offset != previous_end or start + offset + size > len(source):
            raise ValueError("unexpected Antigravity ASAR layout")
        data = source[start + offset:start + offset + size]
        if any(entry is target for target in targets):
            if b'require("electron")' not in data:
                raise ValueError("account switcher Electron anchor is missing")
            updated = unpatch(data, PAYLOAD_START, PAYLOAD_END)
            if payload is not None:
                updated += PAYLOAD_START + payload + PAYLOAD_END
            if updated != data:
                data = updated
                changed = True
                integrity = entry.get("integrity")
                if integrity:
                    block_size = integrity["blockSize"]
                    digest = lambda value: hashlib.sha256(value).hexdigest()
                    integrity.update(hash=digest(data), blocks=[digest(data[index:index + block_size])
                                                               for index in range(0, len(data), block_size)])
        entry.update(offset=str(len(contents)), size=len(data))
        contents.extend(data)
        previous_end = offset + size

    if not changed:
        return source
    if start + previous_end != len(source):
        raise ValueError("unexpected trailing data in Antigravity ASAR")
    encoded = json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode()
    padded = encoded + bytes(-len(encoded) % 4)
    return struct.pack("<4I", 4, len(padded) + 8, len(padded) + 4, len(encoded)) + padded + contents
