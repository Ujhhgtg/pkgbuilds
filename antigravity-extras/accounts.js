function antigravityExtrasAccountPanel({ react, auth, useSelect, useRefreshProfile, currentEmail, Section, Rows, Row, Button, authState, supported }) {
    const bridge = window.antigravityExtrasAccounts;
    const activity = useSelect(antigravityExtrasAccountsActivity);
    const refreshProfile = useRefreshProfile();
    const [saved, setSaved] = react.useState([]);
    const [pending, setPending] = react.useState(false);
    const [error, setError] = react.useState("");
    const [loading, setLoading] = react.useState(true);
    const activityNow = react.useRef(activity);
    activityNow.current = activity;
    const signedIn = authState === "signedIn";
    const activityBlocksSwitch = () => activityNow.current === "busy" || (signedIn && activityNow.current !== "idle");
    const [resolvedEmail, setResolvedEmail] = react.useState("");
    const profileEmail = currentEmail?.trim();
    const email = profileEmail || resolvedEmail;
    const refresh = async () => {
        const response = await bridge.list();
        if (response.error) throw new Error(response.error);
        setSaved(response.result);
    };
    react.useEffect(() => {
        if (!bridge || !supported) return;
        refresh().catch(failure => setError(failure.message)).finally(() => setLoading(false));
    }, [bridge, supported]);
    react.useEffect(() => {
        setResolvedEmail("");
        if (!bridge || !supported || !signedIn || profileEmail) return;
        let live = true;
        auth._lsClient?.getUserStatus({}).then(response => {
            if (live) setResolvedEmail(response.userStatus?.email?.trim() || "");
        }).catch(() => {});
        return () => { live = false; };
    }, [bridge, auth, signedIn, profileEmail, supported]);
    if (!bridge || !supported) return null;

    const call = async (method, ...args) => {
        const response = await bridge[method](...args);
        if (response.error) throw new Error(response.error);
        return response.result;
    };
    const run = async (operation, account) => {
        if (pending || loading || (operation === "login" && activityBlocksSwitch())) return;
        setPending(true);
        setError("");
        let previous;
        let switched = false;
        try {
            if (operation === "remove") {
                await call("remove", account.id);
            } else if (operation === "add") {
                await call("add");
            } else {
                const client = auth._lsClient;
                const options = { timeoutMs: 15000 };
                const liveEmail = signedIn ? (await client.getUserStatus({}, options)
                    .then(response => response.userStatus?.email?.trim()).catch(() => "")) || email : null;
                if (activityBlocksSwitch()) throw new Error("Wait for running agents to finish before switching accounts.");
                previous = await call("switch", account.id, liveEmail || null, signedIn);
                switched = true;
                const { authResult } = await client.getAuthStatus({}, options);
                if (!authResult?.hasValidAuth) {
                    const reason = authResult?.uiMessage?.trim() || authResult?.failureDetails?.case;
                    throw new Error(authResult
                        ? `Antigravity could not validate this saved sign-in${reason ? `: ${reason}` : ". No reason was returned. Try Login again; if it keeps failing, add the account again."}`
                        : "Antigravity returned no authentication result. Try Login again.");
                }
                const { userStatus } = await client.getUserStatus({}, options);
                if (userStatus?.email?.trim().toLowerCase() !== account.email.toLowerCase()) {
                    throw new Error("Antigravity did not load the selected account. Try Login again.");
                }
                await auth.checkCurrentAuthStatus();
                if (auth._authState?.state !== "signedIn") {
                    throw new Error("Antigravity could not finish switching accounts. Try Login again.");
                }
                switched = false;
                await call("commit", previous).catch(() => {});
                await refreshProfile();
            }
        } catch (failure) {
            if (switched) {
                try {
                    await call("restore", previous);
                    await auth._lsClient.hasAuthToken({}, { timeoutMs: 15000 });
                    if (signedIn && auth._authState?.state !== "signedIn") await auth.checkCurrentAuthStatus();
                } catch {
                    setError("Switch failed and could not restore the previous session. Your accounts are still saved.");
                    return;
                }
            }
            setError(failure.message);
        } finally {
            try { await refresh(); } catch (failure) { setError(message => message || failure.message); }
            setPending(false);
        }
    };

    const create = react.createElement;
    const blocked = pending || loading || activityBlocksSwitch();
    const button = (label, disabled, onClick) => create(Button, { size: "sm", variant: "secondary", disabled, onClick }, label);
    return create(Section, { title: "Switch Accounts" },
        create(Rows, null,
            create(Row, { label: "Add Account", description: "Save another Google account without switching.",
                rightElement: button("Add", pending || loading, () => run("add")) }),
            ...saved.map(account => {
                const active = signedIn && account.email.toLowerCase() === email.toLowerCase();
                return create(Row, { key: account.id, label: account.email, rightElement:
                    create("div", { className: "flex items-center gap-2" },
                        button("Login", blocked || active, () => run("login", account)),
                        button("Logout", pending || loading || active, () => run("remove", account))) });
            }),
            activity === "busy" && create("div", { className: "px-3 py-2 text-sm text-muted-foreground" }, "Wait for running agents to finish before switching accounts."),
            error && create("div", { className: "px-3 py-2 text-sm text-destructive", role: "alert" }, error)));
}

function antigravityExtrasAccountsActivity(state) {
    const summaries = state.trajectorySummaries;
    if (!summaries) return "unknown";
    const running = [summaries.summaries, summaries.externalSummaries].some(group =>
        Object.values(group ?? {}).some(summary => !summary.killed &&
            (summary.hasRunningSubagents || [2, 3, 4].includes(summary.status))));
    return running ? "busy" : summaries.hasLoadedInitialSummaries ? "idle" : "unknown";
}
