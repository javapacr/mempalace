# Loaded into mempalace.cli via exec (see __init__.py). Not a standalone module.
if __name__ != "mempalace.cli":
    raise ImportError(f"{__name__} is an implementation fragment; import mempalace.cli")

# A writable server first waits for a busy palace to free up, so allow longer
# than that wait before giving up on it.
_UI_START_TIMEOUT_S = 120.0


def _ui_hub(palace_path: str):
    """The healthy hub serving this palace, or None.

    Not ``HubClient.discover``: MEMPALACE_HUB_FORWARD=0 keeps CLI writes local,
    which says nothing about opening the page.
    """
    from ..server_registry import read_live_serverinfo

    info = read_live_serverinfo(palace_path)
    hub = HubClient(palace_path, info) if info else None
    return hub if hub is not None and hub.healthy() else None


def _ui_open(hub, *, browser: bool) -> None:
    """Open the page on ``hub``, signed in by a one-time code.

    The code goes in the URL fragment, which browsers never send anywhere, and
    works once within a minute. The bearer token is never printed or put on a
    command line.
    """
    import json

    with hub._open(f"{hub.base_url}/ui/api/launch", b"{}", 10.0) as response:
        code = json.loads(response.read().decode("utf-8"))["code"]
    url = f"{hub.base_url}/ui/"
    link = f"{url}#code={code}"
    opened = False
    if browser:
        import webbrowser

        opened = webbrowser.open(link)
    if opened:
        print(f"Memory page opened in your browser: {url}")
    else:
        print(f"Open this link within a minute (it works once):\n  {link}")
    if hub.read_only:
        print("The server is read-only, so the page can look but not change anything.")
    sys.stdout.flush()


def cmd_ui(args):
    """Open the memory page, starting a local server first when none is running."""
    import subprocess
    import time

    from .._proc import safe_child_env, safe_module_argv

    palace_path = (
        os.path.abspath(os.path.expanduser(args.palace))
        if args.palace
        else MempalaceConfig().palace_path
    )
    browser = not args.no_browser

    hub = _ui_hub(palace_path)
    if hub is not None:
        try:
            _ui_open(hub, browser=browser)
        except (OSError, ValueError, KeyError) as exc:
            print(
                f"mempalace: the running server at {hub.base_url} did not open the page ({exc}). "
                "If it was started before an update, restart it.",
                file=sys.stderr,
            )
            sys.exit(1)
        return

    child = ["--palace", palace_path]
    backend = _backend_arg(args)
    if backend:
        child += ["--backend", str(backend)]
    child += ["serve", "--host", "127.0.0.1", "--port", str(args.port)]
    if args.read_only:
        child.append("--read-only")
    print("No MemPalace server is running for this palace. Starting one...")
    sys.stdout.flush()
    server = subprocess.Popen(
        safe_module_argv("mempalace.cli", *child),
        env=safe_child_env(),
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + _UI_START_TIMEOUT_S
        while True:
            if server.poll() is not None:
                print(
                    "mempalace: the server did not start (see above). If another MemPalace "
                    "process is writing to this palace, try again when it finishes, or use "
                    "`mempalace ui --read-only`. If the port is taken, pass --port.",
                    file=sys.stderr,
                )
                sys.exit(1)
            hub = _ui_hub(palace_path)
            if hub is not None:
                break
            if time.monotonic() >= deadline:
                print("mempalace: the server did not become ready in time", file=sys.stderr)
                sys.exit(1)
            time.sleep(0.25)
        _ui_open(hub, browser=browser)
        print("Press Ctrl-C to stop the server.")
        sys.stdout.flush()
        server.wait()
    except KeyboardInterrupt:
        pass
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
