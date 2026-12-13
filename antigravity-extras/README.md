# antigravity-extras

Quality-of-life features for Antigravity.

## Skip Tool Checks

`skiptoolscheck` is `off` by default and accepts three modes:

| Mode | Behavior |
| --- | --- |
| `off` | Restore the stock checks. |
| `first` | Skip the `agy_tool_safety` local heuristic and immediately return a passing result. With the bundled chain, neither Flash-Lite nor Hydrogen runs. |
| `second` | Run the local heuristic normally. If it triggers `sir_flash_lite`, send the Flash-Lite request normally, then return a passing result. With the bundled chain, Hydrogen does not run. |

```sh
sudo /usr/bin/antigravity-extras skiptoolscheck first
sudo /usr/bin/antigravity-extras skiptoolscheck second
sudo /usr/bin/antigravity-extras skiptoolscheck off
```

Restart Antigravity after changing the setting. Both active modes return
`Triggered=false`, `Severity=0`, `Confidence=1`, and no error at their respective
stage. `second` treats Flash-Lite request errors as passed too. The old `on`
value is not accepted.

The patch applies in both Auto and Turbo modes; it does not check the current
permission mode. Other monitors retain their original result
handling. Server configuration can change the monitoring chain, so this does
not guarantee that Hydrogen will never be called through another path, or that
the Flash-Lite requests retained by `second` are exempt from quota.

The patch discovers the monitor functions from the ELF and Go function tables,
reads result field offsets from Go type metadata, and uses Capstone to locate
stack slots, the local check entry, and the shared model request continuation.
It has no Antigravity version table, fixed function addresses, or whole-function
hashes. It checks the required instruction structure and executable padding
before writing; unrecognized layouts are skipped and the saved setting is kept.
`skiptoolscheck off` and `restore` restore the original instruction and padding
bytes. Antigravity upgrades reapply the saved setting when the structure matches.

This was verified on Antigravity Desktop 2.36.0, 2.37.0, and 2.39.0 on Linux
x86-64, including instruction emulation for both modes and transitions from
the previous patch format. It requires `python-capstone`.

The 2.39.0 binary does not expose the three monitor names or their default chain
as plain text, so their current runtime configuration has not been verified.
The patch still matches `agy_tool_safety` and `sir_flash_lite` by their runtime
names; if the server renames or replaces those monitors, they will keep their
original behavior.

## Context Cap

The default is `cap=750k` (750,000 tokens). Set a different cap or restore the
stock limits:

```sh
sudo /usr/bin/antigravity-extras cap 512k
sudo /usr/bin/antigravity-extras cap off
```

The cap also applies to bundled 512K checkpoint profiles and, when present,
to a 512K limit applied later at runtime. Other profile limits don't
change. A model's token budget and output reserve can still lower the effective
cap. `cap off` restores the stock 256,000-token default and 512K profile limits.

The cap patch was verified on Antigravity Desktop 2.32.1, 2.33.0, and 2.34.0
on Linux x86-64. Binary fixture tests also cover 2.36.0, 2.37.0, and 2.39.0,
including the runtime limit, repeated changes, and restoration.
It skips binaries where the expected instructions don't match
uniquely and retains your saved setting.

## Context Meter

The meter is on by default. Turn it on or off with:

```sh
sudo /usr/bin/antigravity-extras stats on
sudo /usr/bin/antigravity-extras stats off
```

The ring appears to the right of the model picker once the conversation has
usage data. Hover or focus it to see the estimated token usage and effective
limit. The meter doesn't change the cap.

The meter was verified on 2.32.1, 2.33.0, and 2.34.0. Renderer fixture tests
also cover 2.36.0, 2.37.0, and 2.39.0, including the built-in native indicator
and additional model picker controls. If its renderer anchors don't match
uniquely, the meter patch is skipped.

## Switch Accounts

Account switching is on by default. It requires `python-gobject`, `libsecret`, a Linux
desktop keyring that provides Secret Service, and native Google sign-in. It
doesn't support file-based credentials or Application Default Credentials.

```sh
sudo /usr/bin/antigravity-extras accounts on
sudo /usr/bin/antigravity-extras accounts off
```

After enabling the patch and relaunching Antigravity Desktop, open
**Settings → Account → Switch Accounts** in a local window.

- **Add** opens Google sign-in in a separate session and saves the new account without switching. You can add accounts while agents are running.
- **Login** validates and switches to a saved account without signing out first or reloading. History, projects, and open panels stay in place. If Antigravity rejects a saved sign-in, the switcher restores the previous session and shows an error; remove the rejected account with **Logout** and add it again.
- **Logout** removes an inactive account from the local keyring; it doesn't log out of Google in the browser or revoke a grant.

Every saved account stays visible, including the one you're signed into. Its
**Login** and **Logout** buttons are disabled while it's active. If the account
you're signed into hasn't been saved yet, it is saved automatically when you
switch. You can also select a saved account while signed out or in an incomplete
sign-in flow, without signing into another account first. Signed-out switching
does not wait for authenticated agent summaries to load. Login waits for known
running agents to finish. An unidentified previous credential is kept as a
temporary rollback snapshot and removed after the switch or rollback succeeds.
If authentication fails, the switcher displays Antigravity's returned reason
when available; a failed validation does not by itself mean the account must
be removed and added again.
`accounts off` removes the UI
patch but leaves saved accounts in the keyring; remove them first if desired.

Account page bindings are found from the renderer structure, including direct
and wrapped authentication service access and derived authentication state.
No Antigravity version table or fixed minified variable names are used.
Renderer tests cover 2.36.0, 2.37.0, and 2.39.0 with both the meter and accounts
enabled, repeat application, JavaScript syntax checks, and restoration. Host
patch tests verify ASAR integrity hashes and unchanged unrelated files. The
2.39.0 authentication RPCs were checked in an isolated signed-out session;
switching real saved accounts on 2.39.0 still needs a desktop session check.
