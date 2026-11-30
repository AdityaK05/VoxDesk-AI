# Part 2: local Asterisk and Linphone

**Status: configured, awaiting a real call on the Mac.** Two Linphone user agents register with one native Asterisk PBX. No trunk, public phone number, hosted Linphone account, cloud service, model, subscription or credit card. Public PSTN/mobile calling requires a telecom provider and is outside this INR 0 lab. Use synthetic speech only.

## 1. Check the Mac and select the topology

Open the **project root** in VS Code on the Mac. All shell commands below run there unless explicitly labeled as Asterisk or Linphone console commands. In each new terminal set the same private, non-synced runtime directory:

```sh
export VOXDESK_PBX_DIR="$HOME/.voxdesk-pbx"
```

Inventory only; a missing command is a finding, not a reason to run an installer:

```sh
uname -m
sw_vers
python3 --version
command -v asterisk
asterisk -V
command -v linphonec
ls -d /Applications/Linphone.app
node --version
```

- **Selected: native same-host IPv4 loopback.** Use an existing maintained Asterisk **22 LTS, 22.8 or later in the 22 series**, with the required modules, plus two independent Linphone clients. This keeps both directions of RTP visible in one network namespace. The Python generator requires 3.11+. Only the optional ARI test client uses Node (tested with 24.19); it needs no npm packages. Node is not involved in routing a SIP call.
- **If Asterisk is absent:** stop before startup and share the inventory. Upstream [primarily tests Linux and describes macOS as a port](https://github.com/asterisk/asterisk/blob/22/README.md#supported-operating-systems). Do not assume a Homebrew formula, ARM64 bottle or supported tap. For an approved native build, use a verified upstream 22 release, native ARM64 toolchain/libraries, bundled pjproject, a user-owned prefix, and the modules listed below. No DAHDI hardware, desktop VM or sample PBX is needed. No installation was performed by this project. If native building proves impractical, the next choice is an already-owned Linux host for Asterisk only. Re-plan addresses and firewall rules first; its `127.0.0.1` is not the Mac.
- **Docker Desktop is not the default.** Desktop uses a Linux VM; [host networking](https://docs.docker.com/engine/network/drivers/host/) is opt-in from 4.34, operates at layer 4, and is not ordinary access to the Mac's interfaces. In bridge mode, host-loopback publication of **UDP** 5060 and every UDP port 10000-10019, plus **TCP** 8088, would be necessary but not sufficient. A container listener on its own loopback cannot serve a published port, and publishing does not fix bad SIP Contact or SDP media addresses. Do not mount this native loopback profile in a container, forward router ports, or change binds to `0.0.0.0` to chase one-way audio.

| Listener | Address and purpose |
| --- | --- |
| Asterisk PJSIP | `127.0.0.1:5060/udp`, registrar and call signaling |
| Asterisk RTP/RTCP | `127.0.0.1:10000-10019/udp`, allocated during calls, not persistent listeners |
| Asterisk HTTP/ARI | `127.0.0.1:8088/tcp`, REST and authenticated event WebSocket; AMI disabled |
| Linphone consoles | `1001`: UDP SIP 5062, audio 12000; `1002`: UDP SIP 5064, audio 12004. Adjacent odd ports reserved for RTCP. |

## 2. Prepare and start the private PBX

No package manager, privileged command or service registration is used. **Run preparation once**, then reuse the resulting directory on subsequent starts:

```sh
umask 077
python3 -B -m voxdesk.pbx
python3 -B -S -m unittest discover -s tests -p test_telephony.py -v
stat -f '%Sp %N' "$VOXDESK_PBX_DIR" "$VOXDESK_PBX_DIR/credentials.json" "$VOXDESK_PBX_DIR/etc/sip-auth.conf"
```

The [generator](../voxdesk/pbx.py) creates three independent 256-bit random credentials, private Asterisk config and two matching Linphone profiles. Optional inputs `VOXDESK_SIP_1001_PASSWORD`, `VOXDESK_SIP_1002_PASSWORD` and `VOXDESK_ARI_PASSWORD` are read only when preparing a profile; use distinct securely generated URL-safe strings of 24-128 characters. Secrets go in private files, never in the tracked templates, terminal output or SIP URLs. On macOS, `stat` should show `drwx------` for the directory and `-rw-------` for the secret files. Keep the profile outside cloud sync. Without `VOXDESK_PBX_DIR`, the default is `var/telephony` under the project root.

An existing profile is **not** overwritten or re-keyed. Reuse it for restarts. To pick up changed templates or rotate credentials, stop the test PBX and prepare a **new private directory**, then point all terminals and clients at it. If preparation was interrupted, do not start from a partial profile.

| Complete source | Role |
| --- | --- |
| [asterisk.conf](../telephony/asterisk/asterisk.conf) | Private config, socket, database, log, spool and cache paths. Keeps the installed module and data directories, including ARI documentation. |
| [pjsip.conf](../telephony/asterisk/pjsip.conf) | Local UDP transport, two authenticated endpoints, one dynamic contact per address of record. Generated `sip-auth.conf` supplies digest credentials. `direct_media=no` keeps Asterisk in the media path; `media_address` **and** `bind_rtp_to_media_address` advertise and bind loopback. |
| [extensions.conf](../telephony/asterisk/extensions.conf) | Five destinations: `1001`, `1002`, `6000` (AI receptionist Stasis app, needs the Part 4 gateway running), `6001` (ARI control test) and `6002` (answer + echo). No outbound number pattern. A profile prepared before this dialplan change keeps its old copy: either prepare a **new** private directory, or copy the updated template over `$VOXDESK_PBX_DIR/etc/extensions.conf` and run `ast 'dialplan reload'`. |
| [rtp.conf](../telephony/asterisk/rtp.conf) | Small port range, strict RTP source learning, ICE disabled. Both phones must enable PCMU/G.711 mu-law at 8 kHz. |
| [http.conf](../telephony/asterisk/http.conf), [ari.conf](../telephony/asterisk/ari.conf) | Local HTTP listener and write-capable ARI user `voxdesk` from generated `ari-user.conf`. No wildcard CORS or public HTTP; Basic auth is for loopback only. |
| [modules.conf](../telephony/asterisk/modules.conf), [manager.conf](../telephony/asterisk/manager.conf), [logger.conf](../telephony/asterisk/logger.conf) | Explicit module list, no unrelated channel drivers or AMI listener. Normal notices/warnings/errors go to private `log/messages`; verbose call tracing is available on the console. No audio recording configured. |
| [Linphone profile](../telephony/linphone/linphonerc.in) | One generated rc file per client with the correct identity, registrar, password and ports. |

Before startup, check for collisions. No output from these commands normally means no visible occupant. Do **not** stop unrelated services:

```sh
lsof -nP -iUDP:5060
lsof -nP -iTCP:8088 -sTCP:LISTEN
```

In **terminal A**, start Asterisk in the foreground as your normal user. Always pass the private master config, including for CLI commands:

```sh
asterisk -C "$VOXDESK_PBX_DIR/etc/asterisk.conf" -f -cvvv
```

In **terminal B**, re-export the runtime variable and define this shell helper for the rest of the checks:

```sh
export VOXDESK_PBX_DIR="$HOME/.voxdesk-pbx"
ast() { asterisk -C "$VOXDESK_PBX_DIR/etc/asterisk.conf" -rx "$1"; }
ast 'core show uptime'
ast 'core show settings'
ast 'pjsip show transports'
ast 'pjsip show endpoints'
ast 'dialplan show voxdesk-local'
ast 'http show status'
ast 'ari show users'
lsof -nP -iUDP:5060
lsof -nP -iTCP:8088 -sTCP:LISTEN
```

**Gate:** uptime and the private directories must be correct; both endpoints and all four routes must exist. SIP and HTTP must show `127.0.0.1`, not `*`, `::` or a LAN address. Endpoints without contacts *before* Linphone starts are expected. If a required module fails or the binary binds elsewhere, stop here; keep the first loader error. Do not start a system service in parallel.

## 3. Register two independent Linphones

**Preferred reproducible path: Linphone console.** `linphonec` is a real Linphone SIP client, but not every macOS Desktop distribution ships it. If not on PATH, check `find /Applications/Linphone.app -type f -name linphonec -print` and use the exact returned executable if present. Two accounts on one core are not two independent phones.

In **terminal C**, start `1001`. In **terminal D**, run the second block for `1002`. Each process gets its own HOME and rc file; it does not use a personal Linphone account:

```sh
export VOXDESK_PBX_DIR="$HOME/.voxdesk-pbx"
HOME="$VOXDESK_PBX_DIR/phones/1001" linphonec -c "$VOXDESK_PBX_DIR/phones/1001/linphonerc"
```

```sh
export VOXDESK_PBX_DIR="$HOME/.voxdesk-pbx"
HOME="$VOXDESK_PBX_DIR/phones/1002" linphonec -c "$VOXDESK_PBX_DIR/phones/1002/linphonerc"
```

At each `linphonec>` prompt use `status register`. In terminal B:

```sh
ast 'pjsip show aor 1001'
ast 'pjsip show aor 1002'
ast 'pjsip show contacts'
```

**Gate:** two dynamic contacts at different loopback UDP ports, reaching `Avail` after qualification. An endpoint listing alone is not registration. `pjsip show registrations` reports *outbound trunk registrations* and is not this test.

**Desktop alternative.** Use a GUI as one client plus the other console, or two genuinely isolated GUI instances if your build supports them. Current [upstream launcher](https://github.com/BelledonneCommunications/linphone-desktop/blob/master/Linphone/core/App.cpp) supports test-instance IDs; check the installed build first. With the app in `/Applications`, run from a Mac terminal:

```sh
APP=/Applications/Linphone.app
BIN="$APP/Contents/MacOS/$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$APP/Contents/Info.plist")"
"$BIN" --help
```

Only if `--test-instance` is listed, use the following in **separate terminals**, defining `APP` and `BIN` in each. The environment value is set before Qt creates the instance. Confirm different empty test profiles; do not alter a personal account or register the same extension in both a console and a GUI.

```sh
LINPHONE_TEST_INSTANCE_ID=voxdesk-1001 "$BIN" --test-instance voxdesk-1001
```

```sh
LINPHONE_TEST_INSTANCE_ID=voxdesk-1002 "$BIN" --test-instance voxdesk-1002
```

Choose **use an existing third-party SIP account**, not create a Linphone account. In each GUI enter username/auth ID `1001` or `1002`, domain `127.0.0.1`, registrar/proxy `sip:127.0.0.1:5060;transport=udp`, registration on, UDP, and that ID's generated password. For manual entry, open the private `credentials.json` locally; do not paste it into chat. Allow mic access in macOS Privacy & Security. Select separate free local SIP/audio ports as in the table (or verify distinct automatically assigned ports). Use IPv4, audio only, PCMU enabled, media encryption off for this loopback test, no ICE/STUN/TURN server, no mandatory AVPF. If the build cannot isolate clients or configure the local test as required, use the console profiles or stop and report the version; a second window alone proves nothing.

For GUI profiles, **set the client's own SIP and RTP bind address to `127.0.0.1`**, not just its registrar. Disable unused listening transports. For the port table above, `lsof -nP -iUDP:5062 -iUDP:5064` checks the signaling sockets; during the call, `lsof -nP -iUDP:12000 -iUDP:12004` checks the audio sockets. Substitute the actual local ports if different. If the GUI cannot restrict its listeners or shows a wildcard bind, quit that instance and use the generated console profile; do not widen the PBX bindings.

## 4. Make the actual calls

1. **Peer call:** at `1001` run `call sip:1002@127.0.0.1:5060`. At `1002` run `answer` (or use the corresponding GUI buttons). In terminal B run `ast 'core show channels'` and `ast 'pjsip show channelstats'` **during** the call. Expect two PJSIP legs; RTP receive/transmit counters should increase on both while speaking.
2. **Listen in both directions.** Use two headsets/audio devices if possible (`soundcard list`, then `soundcard use <index>` in each console). Speak a different test phrase from each endpoint; confirm it is heard at the other endpoint, not directly across the room or through microphone monitoring. Then `terminate` at one console. Ringing, a SIP `200 OK`, an echo call or packet counters alone do not pass this gate. Stop here on one-way/silent audio.
3. **Echo media test:** from `1001` run `call sip:6002@127.0.0.1:5060`. No second phone has to answer. Speak and listen for your own words returned by Asterisk's `Echo()`. Press `#` in the GUI or `terminate` in the console. Run `ast 'core show channels'` again; a quiet test PBX should have zero active channels. Repeat the call to verify cleanup. This is a media test, **not an AI response**; `6000` is the AI route and fails politely until the Part 4 gateway is attached.

For packet-level debugging use terminal **A's Asterisk CLI** briefly during a test call:

```text
pjsip set logger on
rtp set debug on
pjsip show channelstats
rtp set debug off
pjsip set logger off
```

Look for `REGISTER` challenged then accepted, INVITE/answer/ACK, SDP `c=IN IP4` and `m=audio`, and **received and sent** RTP for each active leg. Also run `lsof -nP -a -c asterisk -iUDP:10000-10019` from terminal B while connected. Do not share full traces: SIP headers can contain digest authorization, call identifiers and addresses. A UDP port check with `nc` is not proof of audio.

## 5. Verify ARI after SIP and audio pass

Use the same profile and synthetic calls. Check the HTTP server without credentials:

```sh
curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' 'http://127.0.0.1:8088/ari/asterisk/info?only=system'
```

Expect `401`, not `200`. To check authenticated HTTP manually, use `curl --noproxy '*' --user voxdesk 'http://127.0.0.1:8088/ari/asterisk/info?only=system'` and type the ARI password at curl's local prompt. Do not put it in a URL or command argument.

From terminal B run the [one-call ARI probe](../telephony/ari-probe.mjs) with an existing compatible Node 24 runtime. It reads the private profile directly (or uses `VOXDESK_ARI_PASSWORD` if explicitly set). Do not route localhost through a proxy:

```sh
node telephony/ari-probe.mjs
```

Wait for `WebSocket open`, then within 90 seconds dial `call sip:6001@127.0.0.1:5060` from `1001`. Let the probe hang up. The authenticated `/ari/events?app=voxdesk-probe` WebSocket registers the Stasis application; it does **not** carry audio. Expected evidence: anonymous `401`, authenticated `200` with actual PBX version, `StasisStart`, REST answer `204`, REST hangup `204`, then confirmation of `StasisEnd` for **the same channel ID**. The probe ignores ordinary peer and echo routes. A successful `curl` alone does not pass the WebSocket/control gate. If interrupted, hang up the phone and verify no lingering channels. No Python media gateway or ExternalMedia channel is created in Part 2.

## Troubleshooting and shutdown

| Symptom | First discriminating check |
| --- | --- |
| No control socket or process exits | Read the first foreground error and `log/messages` in the private profile. Check `-C`, permissions, port collisions and installed modules/data from the same Asterisk build. An absent required module is a blocker, not a reason to turn on every driver. |
| No contact or repeated `401` | One challenge on REGISTER is normal. Check username, auth ID, realm `voxdesk-local`, correct private profile and UDP destination. A `403` or repeated challenges are not registration. |
| `404`, `488` or call never rings | Check `dialplan show voxdesk-local`, qualified contacts and `pjsip show endpoint 1002`. Match PCMU, ordinary unencrypted RTP/AVP and audio only. Confirm the second client is an independent process. |
| Connected but one-way/silent | Compare both SDP addresses/ports with the RTP trace and client port table. Check input permissions, selected sound devices and mute. Keep direct media off; do not forward internet ports. |
| ARI fails | Connection refused: check HTTP bind. `401` with credentials: check the profile/user. `404`: check `module show like res_ari` and `http show status`. No event: connect WS **before** dialing `6001`, not `6000`. Missing Node/unsupported WebSocket headers: leave this gate open and report the version; do not install an npm client. |

In each Linphone console `quit`. Then in terminal B run `ast 'core stop gracefully'`. Do not stop a system-wide Asterisk service. A transport/bind change needs a full restart of the private PBX; a dialplan-only change in its runtime config can use `ast 'dialplan reload'`.

## Completion record

Local developer checks: [Python config/renderer tests](../tests/test_telephony.py) and [Node protocol-fixture tests](../tests/ari-probe.test.mjs). Re-run the latter with `node --test tests/ari-probe.test.mjs` in the project root. Fixtures exercise the client, not Asterisk, Linphone or macOS audio.

- [ ] Asterisk starts on the Mac; expected private directories and loopback listeners confirmed.
- [ ] `1001` registers.
- [ ] `1002` registers at a different contact.
- [ ] `1001` calls `1002` successfully.
- [ ] A different phrase is audible in each direction; both legs show RTP.
- [ ] `6002` answers, echoes speech, hangs up and can be called again.
- [ ] Local ARI rejects anonymous access, accepts credentials, emits events and controls `6001`.
- [x] Configuration, startup, debugging and shutdown documented.

Return the Mac/Asterisk versions, redacted `pjsip show contacts`, two audio results, `6000` result and probe status lines (or the **first failed command and its exact error**). No passwords, credentials files, authorization headers or audio recordings. **Part 2 is not complete and telephony/AI integration must not begin until the operator confirms the live checks.** The [standalone Part 3 voice runner](voice.md) does not connect to this PBX.