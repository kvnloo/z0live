# Core-only macOS release

Core is a single broker on loopback, not a rolling voice slot. Prepare from a separate Git checkout; install only during a call-idle window. Do not use the full-stack `install.sh` for core updates: it replaces service definitions and restarts other labels as well.

From a checkout with a reviewed revision and the builder:

```sh
umask 077
staging=$(mktemp -d)
label=com.zer0.z0live.core
live="$HOME/Library/LaunchAgents/$label.plist"
cp -p "$live" "$staging/previous.plist"
python3 deploy/macos/core-release.py "$reviewed_commit" \
  --from-plist "$staging/previous.plist" --output-plist "$staging/candidate.plist" \
  --profile "$primary_hermes_profile" --python "$absolute_python_path"
plutil -lint "$staging/candidate.plist"
```

Use a stable absolute Python 3.11+ interpreter outside working checkouts. The core broker uses the standard library; its login helper runs in the separate installed Hermes runtime. The release has committed runtime files under `~/.local/share/z0live/core-releases/<full commit>` and shares no virtualenv or source with a working checkout. Do not edit a staged tree. The builder copies the existing plist's other keys, port, data and host settings; it makes no live writes and never runs `launchctl`. `run.sh` still sources `~/.config/z0live/voice.env`, which takes precedence over conflicting plist values. Verify effective profile, CORS/public URL, and router settings before switching; preserve existing secrets and don't print them.

During the attended cutover, stop only the core LaunchAgent (`launchctl bootout gui/$(id -u)/com.zer0.z0live.core`); wait for that job and listener to exit. Snapshot the broker store at rest, install the candidate atomically in place of the old plist, and `launchctl bootstrap gui/$(id -u) "$live"`. Confirm the listener PID/cwd, authenticated health and lane status, and a fresh desktop call including delegation. Roll back by booting the candidate out, waiting for exit, atomically restoring `previous.plist`, and bootstrapping it. Keep the preflight backup; do not overwrite the live DB on ordinary code rollback. Restore a consistent data snapshot only if necessary and reconcile any post-cutover writes first.
