# Renpho R-A009 Mini BLE protocol

This spec covers the R-A009 Mini, with the basic ES-26BB flavor of the ES-26BB /
ESCS20M protocol. It describes the commands and notifications known to the
standalone listener, the local production adapter and the matching public
handlers. It is not a map of every firmware opcode.

**Verified on hardware (Dec 2026)** means observed on an R-A009 over macOS
CoreBluetooth on Dec 13, 2026. **Verified from capture** refers to the earlier
retained advertisement, processed measurement, or GATT log records. **Inferred**
means the field or interpretation still relies on code or related hardware.
The live test used personal data; the observations below omit it and all
fixture weights, impedance values, and timeline examples are synthetic.

## Advertisement and GATT

The advertisement record is a discovery hint. Obtain the reading over GATT.

| Advertisement field | Observed shape and interpretation | Evidence |
| --- | --- | --- |
| Local Name | `R-A009`; the production adapter also recognizes a case-insensitive name containing `r-a009` or the exact name `es-26bb-b`. | R-A009 verified from capture; alternate matching rule inferred from adapter. |
| Connectable | True in the retained matching advertisements. | Verified from capture. |
| Service UUID list and service data | Both empty in the retained matching advertisements. Do not require the service to be advertised when the name matches. The CLI also accepts an unnamed advertiser listing `0x1A10` and checks GATT before any write. | Empty lists verified from capture; unnamed discovery is a client rule. |
| Manufacturer data, offsets 0 to 1 (2 bytes) | Noble's buffer begins with the company identifier, unsigned little endian. Do not use it as a device selector. | Byte interpretation inferred from Noble adapter. |
| Manufacturer data, offsets 2 to 13 (12 bytes) | Vendor bytes, private and opaque. Across the matching records the complete 14-byte buffer was invariant and did not contain `55 AA`. The production source suggests a model and device identity; their locations and byte order are unknown. No broadcast weight parser is used. | Size, invariance and absence of magic verified from capture; internal layout and absence of an encoded weight inferred. |
| Peer identifier | The operating system supplies a native identifier (CoreBluetooth peripheral UUID on macOS, address on Linux). The CLI publishes a local opaque selection ID. | Native identifier present in the capture; public ID is client policy. |

| Role | Short UUID | Full UUID | Evidence |
| --- | --- | --- | --- |
| Primary service | `0x1A10` | `00001a10-0000-1000-8000-00805f9b34fb` | Service identified in historical GATT logs; full form expanded using the Bluetooth base UUID. |
| Scale to host | `0x2A10` | `00002a10-0000-1000-8000-00805f9b34fb` | Inferred from production adapter and public handlers. Subscribe to notifications. |
| Host to scale | `0x2A11` | `00002a11-0000-1000-8000-00805f9b34fb` | Inferred from production adapter and public handlers. Write without response if advertised; use write with response if that is the supported property. |

## Frame envelope

Offsets are zero based. Multibyte numeric fields are unsigned and big endian
unless specified. `N` is the payload length, in bytes. Each input must contain
exactly one frame. Reject a bad preamble, a short or long frame, or a mismatch
between the calculated checksum and the trailing byte.

| Offset | Size | Meaning | Endianness and scaling | Evidence |
| --- | --- | --- | --- | --- |
| 0 | 2 | Fixed preamble `55 AA`. | Literal bytes. | Verified on hardware (Dec 2026) |
| 2 | 1 | Command or notification opcode. | Byte. | Verified on hardware (Dec 2026) for the opcodes noted below. |
| 3 | 2 | Payload length `N`. | BE uint16, number of bytes, excluding envelope and checksum. | Length verified on hardware (Dec 2026) for short frames. A nonzero high byte remains inferred. |
| 5 | `N` | Payload described below. | Depends on opcode. | See individual fields. |
| `5+N` | 1 | Additive checksum. | Sum the bytes from offset 0 through `4+N`, then mask with `0xFF`. | Verified on hardware (Dec 2026); all observed checksums matched. |

The original listener treats offset 3 as a subcommand and offset 4 as an 8-bit
length. The production adapter and the openScale basic handler read the pair
as a 16-bit length. The two interpretations give the same frames for the
known short layouts. The library uses the production interpretation; packets
with a nonzero length high byte are unverified on this hardware.

Worked checksum for the start command: the bytes
`55 AA 90 00 04 01 00 00 00` sum to `0x194`. The low byte is `0x94`, so the
complete frame is `55 AA 90 00 04 01 00 00 00 94`.

## Host commands

These offsets include the five-byte header.

| Opcode, payload length | Offset | Size | Meaning | Endianness and scaling | Evidence |
| --- | --- | --- | --- | --- | --- |
| `0x90`, 4, start | 5 | 1 | Start or resume reporting. Display selector `02` corresponds to lb; `01` is the candidate kg selector. | Enum; notification weight is still in 0.01 kg with the lb selector. | Start and `02` verified on hardware (Dec 2026): the display stayed in lb and status reported `02`. A physical change of units, `01`, and persistence are inferred. |
| `0x90` | 6 | 1 | `00`, purpose unknown. | Literal. | Inferred |
| `0x90` | 7 | 1 | `00` for the basic session. A sibling BIA flow uses `01`; do not send it to the target. | Enum; persistence/effect of other modes unknown on R-A009. | Inferred |
| `0x90` | 8 | 1 | `00`, purpose unknown. | Literal. | Inferred |
| `0x95`, 1, offline ACK | 5 | 1 | `01` acknowledges a stored record. Frame: `55 AA 95 00 01 01 96`. May consume the device's history entry or suppress its retransmission. | Literal. | Inferred |

The package sends only `0x90`, including on resends. `--unit lb` (the default)
uses the production adapter's frame `55 AA 90 00 04 02 00 00 00 95`.
`--unit kg` uses `55 AA 90 00 04 01 00 00 00 94`, which was not tested on
this device. The package never acknowledges offline records or sends
profile, history or configuration commands. The `history` command uses
the same start writes as a reading session and listens for stored records.

## Scale notifications

The decoder accepts the listed minimum lengths for notifications, with any
extra payload bytes surfaced as `unparsed_hex`. It keeps unknown opcode
payloads as hex and does not infer a measurement from them.

| Opcode, payload length | Offset | Size | Meaning | Endianness and scaling | Evidence |
| --- | --- | --- | --- | --- | --- |
| `0x10`, at least 1, callback | 5 | 1 | Value `01` acknowledged each start. The client treats this as informational. | Byte. | Start acknowledgment verified on hardware (Dec 2026); other values and behavior for other requests remain inferred. |
| `0x11`, 1 to 5 known, status | 5 | 1 | Power/session state. `01` on or measuring; `00` ending or powering off. | Enum. | Active power/status field verified on hardware (Dec 2026); shutdown value `00` remains inferred. |
| `0x11`, if present | 6 | 1 | Display unit. `02` for lb, likely `01` for kg. | Enum. | Offset and `02` verified on hardware (Dec 2026); `01` and other values remain inferred or unknown. |
| `0x11`, if present | 7 | 1 | Unknown status byte. The original listener labels this precision without corroboration. | Byte, unscaled. | Inferred; meaning unknown. |
| `0x11`, if present | 8 | 1 | Count of stored records. | Byte, records. | Verified on hardware (Dec 2026); the count matched the records received. |
| `0x11`, if present | 9 | 1 | Unknown flag. There is no evidence it is a battery percentage. | Byte, unscaled. | Inferred; meaning unknown. |
| `0x14`, at least 7, weight | 5 | 1 | `00` or `10` settling, `01` or `11` final lock. The client follows the production adapter: a low nibble of `1` signals final; other positive weight frames can contribute to settling. | Byte; meaning of the high nibble and other codes unknown. | `00` settling and `01` lock verified on hardware (Dec 2026). Other codes and the general low-nibble rule remain inferred. |
| `0x14` | 6 | 4 | Weight. | BE uint32, divide by 100 for kg. | Verified on hardware (Dec 2026); conversion matched the lb display. |
| `0x14` | 10 | 2 | Impedance reading, if available. | BE uint16 in ohms; the client maps zero to absent. | Offset, encoding and nonzero readings verified on hardware (Dec 2026). Zero behavior remains a client convention. |
| `0x15`, at least 10, stored | 5 | 4 | Historical weight. | BE uint32, divide by 100 for kg. | Verified on hardware (Dec 2026): decoded values were plausible. |
| `0x15` | 9 | 2 | Historical impedance. | BE uint16 in ohms; zero is reported as absent. | Verified on hardware (Dec 2026): decoded values were plausible. |
| `0x15` | 11 | 4 | Age of the stored record when reported. | BE uint32, seconds before receipt. | Verified on hardware (Dec 2026): decoded values were plausible. Absolute ages were not independently checked. |
| `0x18`, at least 9, extended | 5 | 3 | Opaque prefix, interpretation unknown. | Bytes. | Inferred from local adapter. |
| `0x18` | 8 | 4 | Candidate weight. | BE uint32, divide by 100 for kg. | Inferred from local adapter; sibling offsets differ. |
| `0x18` | 12 | 2 | Candidate impedance. | BE uint16 in ohms; zero is reported as absent. | Inferred from local adapter; additional bytes may carry a second resistance in a sibling flow. |
| Any | After the last field above | Remainder | Trailing extension bytes, if present. | Opaque. | Inferred; meaning unknown. |

The old listener guessed at 3- and 5-byte `0x14` layouts and short or alternate
`0x15` records. The package uses the production adapter's minimum lengths and
rejects shorter frames. The related ESCS20M BIA flow has extra profile and
history commands `0x96`, `0x97` and `0x99`, notifications `0x16`, `0x17` and
`0x19`, and `AD`/`AF` fragmentation. The basic R-A009 client does not implement
that flow or the old `0xFFE0` QN protocol.

## Session and timing

```mermaid
sequenceDiagram
    participant H as Host
    participant S as Scale
    H->>H: Start scanning before step-on
    S-->>H: Connectable R-A009 advertisement
    H->>S: Connect and discover service 0x1A10
    H->>S: Subscribe on 0x2A10
    H->>S: Write start 0x90 on 0x2A11
    opt Status and stored data
        S-->>H: 0x10 callback, 0x11 status, or 0x15 stored record
    end
    loop Waiting for a usable reading
        S-->>H: 0x14 settling readings
        H->>S: Resend 0x90 about every 5 s if still waiting
    end
    alt Final 0x14, recent 0x15, or extended 0x18
        H->>H: Return the first usable reading
    else Power off, link loss, or timeout
        H->>H: Return last settled weight if there was a run of three
    end
    H->>S: Close connection
    H->>H: Watch resumes discovery
```

The production wrapper reports roughly **15 to 30 seconds awake**, with
roughly **8 to 20 seconds holding a settled weight** in the production adapter.
These are operating observations from source comments; they are not firmware
guarantees. Start the scan first and step on promptly. The package refreshes a
waiting scan around every 60 s without an intentional idle gap and closes it
before connecting for compatibility with single adapter operation. It allows
up to 20 s to connect, 15 s to subscribe and send the first start, and 45 s
to wait for a reading after that, subject to the overall caller deadline.
A disconnect can take up to 5 additional seconds to clean up. An unsolicited
status or callback is not required for completion.

For valid `55 AA` frames, completion follows the production adapter's rules.
All accepted readings weigh at least 10 kg; this is a client threshold.
The JSON `source` indicates which rule completed the session:

| Source | Condition |
| --- | --- |
| `live_lock` | `0x14` with a final phase (low nibble of status is 1). Impedance can be absent. |
| `stored` | `0x15` with an age at most 900 seconds, inclusive. Production treats a recent record as a possible weigh-in that happened before it connected. |
| `extended` | `0x18` with a usable weight at the offsets above. |
| `settled` | Same weight in three consecutive settling readings. Keep the last confirmed weight and return it only on a `0x11` power-off, disconnect, or deadline if no complete reading arrived. Report no impedance for this estimate. |

The first usable live, stored, or extended reading wins. A positive settling
weight below 10 kg resets the current run. A different weight starts a new
run without erasing a previously confirmed candidate. Zero-weight and invalid
frames are ignored. The client validates exact framing and checksum before
using a notification; it does not use the production adapter's permissive
legacy offsets for frames that lack the preamble.

`renpho-scale capture --output FILE --unit lb` records start write attempts
and every notification through link loss or deadline, even after the API
would have returned a reading. This preserves late impedance or shutdown
frames and original checksums, and allows comparing the exact start bytes
with the unit shown on the display. The capture has elapsed timestamps and
omits device identifiers and advertisements. Payloads may still contain
personal readings, so share captures privately.

## Verified session timeline

On Dec 13, 2026, the lb session passed on R-A009 with macOS CoreBluetooth.
Settling reports arrived about every 250 ms, and stored records about once
per second interleaved with live data. The capture resent start about every
five seconds and received an acknowledgment each time. `measure` returned a
`live_lock` with its raw notification list. The event order and timing below
illustrate the observed pattern; timestamps and reading values are synthetic.

| Relative ms (illustrative) | Direction | Event |
| --- | --- | --- |
| 0 | Host to scale | Start `0x90` with lb selector. |
| 45 | Scale to host | `0x10` acknowledges start; `0x11` reports lb and a stored count. |
| 250, 500, 750 | Scale to host | `0x14` settling with status `00`. |
| 1,000 | Scale to host | First `0x15` stored record, e.g. 41.20 kg at age 7,200 s. |
| 2,250 | Scale to host | `0x14` lock with status `01`, e.g. 42.00 kg and 520 ohms. |
| 5,000 | Host to scale | Capture still open; resend `0x90`. |
| 5,045 | Scale to host | `0x10` acknowledges resend; stored reports can continue. |

## Source trail

The [legacy listener](../renpho_ble_listener.py) was compared with the local
patched production `renpho-es26bb.ts` adapter, its Noble GATT path, the wrapper's
timing notes, and the existing advertisement, measurement, and operational
records. The R-A009 local files are not included. Public cross-checks:
[ble-scale-sync's ES-26BB adapter](https://github.com/KristianP26/ble-scale-sync/blob/main/src/scales/renpho-es26bb.ts),
[openScale's basic ES-26BB handler](https://github.com/oliexdev/openScale/blob/master/android_app/app/src/main/java/com/health/openscale/core/bluetooth/scales/RenphoES26BBHandler.kt)
and [its related ESCS20M BIA handler](https://github.com/oliexdev/openScale/blob/master/android_app/app/src/main/java/com/health/openscale/core/bluetooth/scales/ESCS20MHandler.kt).
These are references for behavior and wire layout; no code from them is included.
