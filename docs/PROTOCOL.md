# Renpho R-A009 Mini BLE protocol

This spec covers the R-A009 Mini, with the basic ES-26BB flavor of the ES-26BB /
ESCS20M protocol. It describes the commands and notifications known to the
standalone listener, the local production adapter and the matching public
handlers. It is not a map of every firmware opcode.

**Verified from capture** means present in the retained R-A009 advertisement
records, measurement export, or operational log, as stated. **Inferred** means
the byte layout or meaning comes from source code or related firmware, and the
retained R-A009 files cannot confirm it. The measurement export contains
processed readings, including weight and nonzero resistance, rather than raw
GATT bytes. The operational log shows the service being used and notification
subscription, with no saved notification or write hex. That evidence cannot
verify a checksum, field offset, phase bit, or the packet that produced an
individual reading. All worked frames and test fixtures use synthetic data.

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
| 0 | 2 | Fixed preamble `55 AA`. | Literal bytes. | Inferred |
| 2 | 1 | Command or notification opcode. | Byte. | Inferred |
| 3 | 2 | Payload length `N`. | BE uint16, number of bytes, excluding envelope and checksum. | Inferred. Basic opcodes in the sources all have zero at offset 3. |
| 5 | `N` | Payload described below. | Depends on opcode. | Inferred |
| `5+N` | 1 | Additive checksum. | Sum the bytes from offset 0 through `4+N`, then mask with `0xFF`. | Inferred |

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
| `0x90`, 4, start | 5 | 1 | Display-unit selector. `01` for kg in the legacy listener and public handler, `02` for lb in the local production adapter. | Enum; notification weight remains in 0.01 kg. | Inferred |
| `0x90` | 6 | 1 | `00`, purpose unknown. | Literal. | Inferred |
| `0x90` | 7 | 1 | `00` for the basic session. A sibling BIA flow uses `01`; do not send it to the target. | Enum; persistence/effect of other modes unknown on R-A009. | Inferred |
| `0x90` | 8 | 1 | `00`, purpose unknown. | Literal. | Inferred |
| `0x95`, 1, offline ACK | 5 | 1 | `01` acknowledges a stored record. Frame: `55 AA 95 00 01 01 96`. May consume the device's history entry or suppress its retransmission. | Literal. | Inferred |

The package sends only the fixed `0x90` start frame above, including on
resends. The selector in that frame may set the scale display to kg.
`--unit lb` converts the result on the host. The package never acknowledges
offline records or sends profile, history or configuration commands.

## Scale notifications

The decoder accepts the listed minimum lengths for notifications, with any
extra payload bytes surfaced as `unparsed_hex`. It keeps unknown opcode
payloads as hex and does not infer a measurement from them.

| Opcode, payload length | Offset | Size | Meaning | Endianness and scaling | Evidence |
| --- | --- | --- | --- | --- | --- |
| `0x10`, at least 1, callback | 5 | 1 | Raw callback value. The basic handler interprets `01` as success; the sibling handler interprets `00` as BIA mode and `01` as weight-only mode. Treat it as informational. | Byte. | Inferred; semantics unresolved on R-A009. |
| `0x11`, 1 to 5 known, status | 5 | 1 | `01` on or measuring; `00` ending or powering off. | Enum. | Inferred |
| `0x11`, if present | 6 | 1 | Display unit, likely `01` kg, `02` lb. Other values unknown. | Enum. | Inferred |
| `0x11`, if present | 7 | 1 | Unknown status byte. The original listener labels this precision without corroboration. | Byte, unscaled. | Inferred; meaning unknown. |
| `0x11`, if present | 8 | 1 | Count of stored records. | Byte, records. | Inferred |
| `0x11`, if present | 9 | 1 | Unknown flag. There is no evidence it is a battery percentage. | Byte, unscaled. | Inferred; meaning unknown. |
| `0x14`, at least 7, weight | 5 | 1 | `00` or `10` settling, `01` or `11` final lock. The production adapter checks the low nibble; the package accepts only the two enumerated final values. | Byte; meaning of the high nibble and other codes unknown. | Inferred |
| `0x14` | 6 | 4 | Weight. | BE uint32, divide by 100 for kg. | Inferred |
| `0x14` | 10 | 2 | Impedance reading, if available. | BE uint16, likely ohms; zero is reported as absent. | Layout inferred; nonzero resistance exists in processed measurements. |
| `0x15`, at least 10, stored | 5 | 4 | Historical weight. | BE uint32, divide by 100 for kg. | Inferred |
| `0x15` | 9 | 2 | Historical impedance. | BE uint16 in ohms; zero is reported as absent. | Inferred |
| `0x15` | 11 | 4 | Age of the stored record when reported. | BE uint32, seconds before receipt. | Inferred |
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
    loop Waiting for final lock
        S-->>H: 0x14 settling readings
        H->>S: Resend 0x90 about every 5 s if still waiting
    end
    alt 0x14 final lock
        S-->>H: 0x14 status 0x01 or 0x11
        H->>S: Disconnect and return the reading
    else No lock before stop, link loss, or timeout
        H->>H: Do not promote settling or stored readings
        H->>H: Watch resumes discovery
    end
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

- Accept a live weight only when its checksum and declared length validate,
  its final code is explicitly known, and its weight is greater than zero and
  at most 300 kg. This upper bound is a client sanity check.
- Report the first final lock even if impedance is absent. If the device sends
  a later impedance result, this version may have disconnected before it arrives.
- The production adapter can use a recent stored record, an extended final,
  or repeated equal settling frames upon shutdown. The standalone client
  requires a live final lock, so it can return no reading for a session that
  production accepts.
- A capture of a full R-A009 session is still needed to verify the exact wire
  layout and checksums, notification order and options, extended offsets, and
  what changes when the display unit differs.

## Source trail

The [legacy listener](../renpho_ble_listener.py) was compared with the local
patched production `renpho-es26bb.ts` adapter, its Noble GATT path, the wrapper's
timing notes, and the existing advertisement, measurement, and operational
records. The R-A009 local files are not included. Public cross-checks:
[ble-scale-sync's ES-26BB adapter](https://github.com/KristianP26/ble-scale-sync/blob/main/src/scales/renpho-es26bb.ts),
[openScale's basic ES-26BB handler](https://github.com/oliexdev/openScale/blob/master/android_app/app/src/main/java/com/health/openscale/core/bluetooth/scales/RenphoES26BBHandler.kt)
and [its related ESCS20M BIA handler](https://github.com/oliexdev/openScale/blob/master/android_app/app/src/main/java/com/health/openscale/core/bluetooth/scales/ESCS20MHandler.kt).
These are references for behavior and wire layout; no code from them is included.
