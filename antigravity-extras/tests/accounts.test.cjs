const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const root = path.resolve(__dirname, '..');

function panel({ rejected = false, busy = false, loaded = true, authState = 'signedIn', noResult = false } = {}) {
    const calls = [];
    const oldEmail = 'old@example.com', newEmail = 'new@example.com';
    const saved = [{ id: 'a'.repeat(32), email: newEmail }];
    let liveEmail = oldEmail, cursor = 0;
    const slots = [], effects = [];
    const react = {
        createElement: (type, props, ...children) => ({ type, props, children }),
        useState(initial) {
            const i = cursor++;
            if (!(i in slots)) slots[i] = initial;
            return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; }];
        },
        useRef(initial) {
            const i = cursor++;
            return slots[i] ??= { current: initial };
        },
        useEffect(effect, deps) {
            const i = cursor++;
            if (!slots[i] || deps.some((v, j) => v !== slots[i][j])) effects.push(effect);
            slots[i] = deps;
        },
    };
    const bridge = {
        async list() { calls.push('list'); return { result: saved }; },
        async switch(id, email, signedIn) {
            calls.push('switch');
            assert.equal(id, saved[0].id);
            assert.equal(email, authState === 'signedIn' ? oldEmail : null);
            assert.equal(signedIn, authState === 'signedIn');
            liveEmail = newEmail;
            return { result: 'b'.repeat(32) };
        },
        async restore(id) { calls.push('restore'); assert.equal(id, 'b'.repeat(32)); liveEmail = oldEmail; return {}; },
        async commit(id) { calls.push('commit'); assert.equal(id, 'b'.repeat(32)); return {}; },
    };
    const auth = {
        _authState: { state: authState },
        _lsClient: {
            async getUserStatus() { calls.push('getUserStatus'); return { userStatus: { email: liveEmail } }; },
            async getAuthStatus() {
                calls.push('getAuthStatus');
                return noResult ? {} : { authResult: { hasValidAuth: !rejected, uiMessage: rejected ? 'Network request failed' : '' } };
            },
            async hasAuthToken() { calls.push('hasAuthToken'); return { hasToken: true }; },
        },
        async checkCurrentAuthStatus() { calls.push('checkCurrentAuthStatus'); auth._authState.state = 'signedIn'; },
    };
    const context = vm.createContext({ window: { antigravityExtrasAccounts: bridge } });
    vm.runInContext(fs.readFileSync(path.join(root, 'accounts.js'), 'utf8'), context);
    const summary = { trajectorySummaries: { hasLoadedInitialSummaries: loaded,
        summaries: busy ? { agent: { status: 2 } } : {}, externalSummaries: {} } };
    const props = { react, auth, useSelect: select => select(summary),
        useRefreshProfile: () => async () => { calls.push('refreshProfile'); },
        currentEmail: oldEmail, authState, supported: true,
        Section: 'section', Rows: 'rows', Row: 'row', Button: 'button' };
    function render() { cursor = 0; return context.antigravityExtrasAccountPanel(props); }
    function nodes(tree) {
        return !tree || typeof tree !== 'object' ? [] :
            [tree, ...[...tree.children, tree.props?.rightElement].flat(Infinity).flatMap(nodes)];
    }
    return { calls, render, effects, login: tree => nodes(tree).find(n => n.type === 'button' && n.children[0] === 'Login'),
        errors: tree => nodes(tree).filter(n => n.props?.role === 'alert').flatMap(n => n.children),
        get email() { return liveEmail; } };
}

async function ready(options) {
    const view = panel(options);
    view.render();
    view.effects.splice(0).forEach(effect => effect());
    await new Promise(resolve => setImmediate(resolve));
    view.calls.length = 0;
    return view;
}

test('Login validates the new account, updates auth, and refreshes the profile', async () => {
    const view = await ready();
    const login = view.login(view.render());
    assert.equal(login.props.disabled, false);
    await login.props.onClick();
    assert.deepEqual(view.calls, ['getUserStatus', 'switch', 'getAuthStatus', 'getUserStatus',
        'checkCurrentAuthStatus', 'commit', 'refreshProfile', 'list']);
    assert.equal(view.email, 'new@example.com');
    assert.deepEqual(view.errors(view.render()), []);
});

test('a rejected saved credential restores the previous account', async () => {
    const view = await ready({ rejected: true });
    await view.login(view.render()).props.onClick();
    assert.deepEqual(view.calls, ['getUserStatus', 'switch', 'getAuthStatus', 'restore', 'hasAuthToken', 'list']);
    assert.equal(view.email, 'old@example.com');
    assert.match(view.errors(view.render())[0], /Network request failed/);
    assert.doesNotMatch(view.errors(view.render())[0], /Remove the account/);
});

for (const authState of ['signedOut', 'licensePicker', 'validatingLogin']) {
    test(`Login works from ${authState} without signing into another account first`, async () => {
        const view = await ready({ authState });
        const login = view.login(view.render());
        assert.equal(login.props.disabled, false);
        await login.props.onClick();
        assert.equal(view.email, 'new@example.com');
        assert.deepEqual(view.calls, ['switch', 'getAuthStatus', 'getUserStatus',
            'checkCurrentAuthStatus', 'commit', 'refreshProfile', 'list']);
        assert.deepEqual(view.errors(view.render()), []);
    });
}

test('signed-out Login does not wait for authenticated agent summaries to load', async () => {
    const view = await ready({ authState: 'signedOut', loaded: false });
    const login = view.login(view.render());
    assert.equal(login.props.disabled, false);
    await login.props.onClick();
    assert.equal(view.email, 'new@example.com');
});

test('signed-in Login still waits until running agents can be checked', async () => {
    const view = await ready({ loaded: false });
    const login = view.login(view.render());
    assert.equal(login.props.disabled, true);
    await login.props.onClick();
    assert.deepEqual(view.calls, []);
});

test('a known running agent blocks signed-out switching even before the full list loads', async () => {
    const view = await ready({ authState: 'signedOut', loaded: false, busy: true });
    const login = view.login(view.render());
    assert.equal(login.props.disabled, true);
    await login.props.onClick();
    assert.deepEqual(view.calls, []);
});

test('a missing authentication result is reported separately and rolled back', async () => {
    const view = await ready({ noResult: true });
    await view.login(view.render()).props.onClick();
    assert.equal(view.email, 'old@example.com');
    assert.match(view.errors(view.render())[0], /returned no authentication result/);
});

test('running agents disable Login and prevent account writes', async () => {
    const view = await ready({ busy: true });
    const login = view.login(view.render());
    assert.equal(login.props.disabled, true);
    await login.props.onClick();
    assert.deepEqual(view.calls, []);
});

test('Electron bridge authorizes the local main frame before invoking the keyring', async () => {
    let handler;
    const sender = { mainFrame: { url: 'https://127.0.0.1:12345/' } };
    const context = vm.createContext({ process: { type: 'browser' }, URL,
        require(name) {
            if (name === 'electron') return { ipcMain: { handle(channel, callback) {
                assert.equal(channel, 'antigravity-extras:accounts'); handler = callback;
            } } };
            if (name === './utils') return { getLocalHubWindows: () => [sender], getHubWebContents: value => value };
            if (name === './languageServer') return { getLsPort: () => 12345 };
            if (name === 'node:child_process') return { execFile(file, args, options, done) {
                assert.equal(file, '/usr/bin/python');
                assert.equal(args[1], '/usr/share/antigravity-extras/account-keyring.py');
                return { stdin: { on() {}, end(input) {
                    assert.equal(JSON.parse(input).action, 'list');
                    setImmediate(() => done(null, '{"result":[]}\n'));
                } } };
            } };
            return require(name);
        } });
    vm.runInContext(fs.readFileSync(path.join(root, 'account-host.js'), 'utf8'), context);
    const event = { sender, senderFrame: sender.mainFrame };
    assert.equal(JSON.stringify(await handler(event, { action: 'list' })), '{"result":[]}');
    await assert.rejects(handler({ ...event, senderFrame: { ...sender.mainFrame } }, { action: 'list' }), /local Antigravity/);
    sender.mainFrame.url = 'https://example.com/';
    await assert.rejects(handler(event, { action: 'list' }), /local Antigravity/);
    sender.mainFrame.url = 'https://127.0.0.1:12345/';
    await assert.rejects(handler(event, { action: 'switch', id: 'invalid', signedIn: true }), /Invalid account/);
});
