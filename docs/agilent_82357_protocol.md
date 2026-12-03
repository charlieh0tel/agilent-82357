# Agilent 82357A and 82357B: firmware, hardware model and USB protocol

Source: static analysis of the two firmware images in
`src/pyvisa_agilent82357/firmware/` (`82357a_fw.hex`, 6554 bytes; and
`measat_releaseX1.8.hex`, 6908 bytes).  No adapter was used.

Each fact carries where it is from and how sure it is:

- **C**: read directly from the code at the addresses given.
- **I**: inferred from the code; the reasoning is stated.
- **L**: still from the linux-gpib `agilent_82357a` driver (names, or
  behavior of hardware the firmware only passes through).
- **U**: unknown.

Addresses are firmware addresses, `A` for the 82357A image and `B` for the
82357B image.  Listings: `uv run python tools/agilent_82357_listing.py
tools/agilent_82357a.toml` (or `...b.toml`); needs `dis51`.  The names in
the listings are this analysis's.  Chip registers are named as in the
Cypress EZ-USB FX Technical Reference Manual v1.2 (82357A) and the EZ-USB
FX2 Technical Reference Manual (82357B).  TMS9914A registers, bits and
auxiliary commands are as in the Texas Instruments TMS9914A GPIB
Controller Data Manual; the firmware uses them consistently with it, and
they were not checked against a chip.

## 1. Hardware model

| Fact | 82357A | 82357B | Source |
|---|---|---|---|
| Microcontroller | EZ-USB FX (CY7C646xx): registers at 0x78xx (GPIF, FIFOs, DMA, ports D and E) and 0x7Fxx, CPUCS 0x7F92 | EZ-USB FX2: registers at 0xE6xx, CPUCS 0xE600 | C: A 0x1184-0x1222, 0x1401-0x146B; B 0x0E0B-0x0EE3, 0x145D-0x14AD |
| FX2 variant | - | code reads GPCR2 (0xE50D) bit 4 as the FX2LP firmware framework does | C: B 0x1A93; I for the variant |
| CPU clock | as booted; delays double when CPUCS bit 3 is set | set to 48 MHz, CLKOUT off | C: A 0x148F; B 0x1028-0x1034 |
| GPIB controller access | GPIF single-byte read and write, GPIFADRL = register number | same | C: A 0x183A, 0x18DE; B 0x18A8, 0x18C9 |
| GPIB controller type | a TMS9914: 8 registers; reg 3 written with auxiliary commands 0x08 (feoi), 0x09/0x89 (lon), 0x0A/0x8A (ton), 0x0B (gts), 0x0C (tca); reg 0/1 read as interrupt status with BO at reg 0 bit 4; reg 7 is data | same | C for the use; I for the chip |
| Controller interrupt | INT0#, level sensed; the handler sets a flag and masks INT0 | same | C: A 0x1A6D, 0x11F8; B 0x1AC9, 0x0EB9 |
| Fast data path | GPIF FIFO transactions, 4 waveforms of 32 bytes copied to the GPIF at start | same waveform bytes | C: A table 0x1223-0x12A2; B table 0x1263-0x12E2 (identical) |
| End (EOI) detection in a read | GPIF waveform interrupt (INT4), from a GINT state of the FIFO read waveform | same | C: A 0x1A0F; B 0x0046; I that the tested RDY input is EOI |
| Serial EEPROM | I2C, device address 0xA0/0xA1, 1 address byte | same | C: A 0x16AE, 0x185C; B 0x10CC, 0x18E9 |
| LEDs | port C bits 7 (ACCESS) and 6 (READY) active low, bit 5 (FAIL) active high | same | C: A 0x1965, 0x197C; B 0x1A41, 0x1A4D; L for which LED is which |
| Port D bits 0-2 | hardware control register bits 0-2 | same | C: A 0x0E3D; B 0x09A1; L for the names (9914 reset released, system controller, no parallel poll) |
| Port D bit 6 | high during every single-byte 9914 write and interrupt service | same | C: A 0x183D, 0x12A8; B 0x18AB, 0x12E5; U what it drives |
| Port D bits 3, 5, 7 | start-up: bit 7 low, bit 5 pulsed 242 times then left as before, bit 3 set | start-up: bit 7 low, bit 5 set, 500 ms, bit 3 set | C: A 0x1394-0x13FE; B 0x0EE4-0x0EFD; I a supply soft start; L names these 5 V output, oscillator and CPLD supply |
| Port A bit 0 (A), bit 2 (B) | low while the data-out register or the bus status register is accessed, and while a byte goes out through the 9914 | same | C: A 0x19BB; B 0x1A88; U what it drives |

GPIF waveforms (I, decoded per the FX manual's waveform descriptor
format; WFSELECT = 0x1B selects them):

| Waveform | Use | States |
|---|---|---|
| 0 | single write (register write) | data driven, CTL = 0x21 for 5 clocks, then idle 0x39 |
| 1 | single read (register read) | CTL = 0x31 for 7 clocks, sample, idle |
| 2 | FIFO write (fast talker) | state 0: data driven for the T1 count (byte 0x40 of the table, default 0x1C); then decision states on RDY1 and RDY2 with CTL0 low in between |
| 3 | FIFO read (fast listener) | decision states on RDY3 with CTL1 and CTL2 toggled; one state raises the GPIF waveform interrupt |

So in FIFO transfers the GPIF runs the three-wire handshake itself (CTL0
as DAV when talking; CTL1, CTL2 as RFD and DAC when listening) and the
9914 does not: **I**, from the waveform shapes and from the firmware
sending the first and last byte of a write through the 9914 instead.
Which pin is which bus line is **U**.

## 2. USB

### Descriptors

| | 82357A (A 0x10C7-0x1183) | 82357B (B 0x0F00-0x0FF9) |
|---|---|---|
| bcdUSB | 0x0101 | 0x0200 |
| Device class / subclass / protocol | 0 / 0 / 0 | 0 / 0 / 0 |
| bMaxPacketSize0 | 64 | 64 |
| idVendor, idProduct, bcdDevice | 0x0957, 0x0107, 0x0000 | 0x0957, 0x0718, 0x0000 |
| iManufacturer, iProduct, iSerialNumber | 1, 2, 5 | 1, 2, 5 |
| Device qualifier | none | USB 2.00, 64, 1 configuration |
| Configurations | 1 (value 1), bus powered, 500 mA | 1 (value 1), bus powered, 100 mA, at each speed |
| Interface | 0, alternate 0, 3 endpoints, class 0/0/0 | same |
| Bulk OUT | 0x04, 64 bytes | 0x06, 512 (high speed), 64 (full speed) |
| Bulk IN | 0x82, 64 bytes | 0x82, 512, 64 |
| Interrupt IN | 0x86, 8 bytes, interval 1 | 0x88, 8 bytes, interval 1 |
| String 1 | "Agilent Technologies, Inc." | same |
| String 2 | "82357A (041012-10:21)" | "82357B ()" |
| Strings 3, 4 | not strings (4 and 2 byte descriptors) | "HIGHSPEED", "FULLSPEED" (iConfiguration) |
| String 5 | serial number, "US12345678" until replaced from the EEPROM | same |

All **C**.  The 82357B swaps its configuration and other-speed
configuration descriptors and sets its bulk packet size (RAM 0x54:0x55)
in the high-speed and USB-reset interrupts (C: B 0x175B, 0x17BC).

### Start-up, renumeration, EEPROM

| Step | Fact | Source |
|---|---|---|
| 1 | One byte is read from the EEPROM at its current address.  Unless it is 0x55 or 0xFF the firmware goes to the failure state (below). | C: A 0x0FEB-0x0FFE; B 0x100C-0x101F |
| 2 | EEPROM address is set to 9; the byte there is read; if 0x55 the next 10 bytes replace the 10 characters of string 5 (the serial number). | C: A 0x1032-0x1069; B 0x105F-0x1096 |
| 3 | 82357A: USBCS DISCON and RENUM set, about 1.5 s wait (3 s if CPUCS bit 3), interrupts cleared, reconnect.  82357B: the same unless RENUM is already set, in which case it stays connected. | C: A 0x146C-0x14BC; B 0x1098-0x10AA, 0x178D-0x17BB; I for the times (delay loop counts, not timed) |
| 4 | Until the first SETUP packet arrives the reconnect is repeated every 50000 passes of a wait loop. | C: A 0x1070-0x10A3; B 0x15CD-0x1600 |
| 5 | Bus-side supplies are started (port D), the 9914 reset bit is released by the firmware (port D bit 0 set), and the command loop runs. | C: A 0x10A5-0x10C5; B 0x1602-0x160D |
| Failure state | FAIL LED on, READY and ACCESS off; EEPROM address set to 9; disconnect and reconnect WITHOUT RENUM (so the chip's own boot identity enumerates again); then nothing but suspend handling.  No command is ever taken. | C: A 0x1816-0x1838; B 0x1884-0x18A6 |
| Suspend | The suspend interrupt sets the abort flag; ports are parked and the CPU idles; on resume all of the firmware's state is initialized again (9914 held in reset, registers at defaults). | C: A 0x17CB, 0x19CE, 0x1558; B 0x199B, 0x1A15, 0x140C |

### Control requests

Standard requests handled: GET_STATUS, CLEAR_FEATURE, SET_FEATURE,
GET_DESCRIPTOR, GET/SET_CONFIGURATION, GET/SET_INTERFACE (the values of
the last two pairs are stored and returned, nothing else).  Anything else
stalls endpoint 0 AND sets bit 7 of the interrupt packet's first byte
(C: A 0x0A6B-0x0D75, 0x1993; B 0x0363-0x057E, 0x0016).

Vendor request: bmRequestType 0xC0, bRequest 0x04, selected by the low
byte of wValue.  Any other bmRequestType with bRequest 4 stalls.  The
reply's first byte is the complement of wValue's low byte.
(C: A 0x0CCE-0x0D43; B 0x04FA-0x0572.)

| wValue | wIndex | Reply | Effect |
|---|---|---|---|
| 0xA0 | bit 0 = 0 | 2 bytes: 0x5F, 0x00 | abort: sets the abort flag, clears "flushing" |
| 0xA0 | bit 0 = 1 | 2 bytes: 0x5F, 0x06 | abort and flush: sets the abort and flushing flags |
| 0xA0 | bit 0 = 1, while already flushing | 2 bytes: 0x5F, 0x07 | nothing (the abort flag is cleared again) |
| 0xB0 | - | 6 bytes: state, flags, count (32 bits, least significant byte first) | then clears bit 0 of the state |
| 0xC1 | - | 2 bytes: 0x3E, 0x00 | none |
| other | - | stall, interrupt packet bit 7 | - |

State byte: bit 0 = the last read or write has finished (set at the end
of every read and write, cleared by reading the status and by the arrival
of any bulk OUT packet); bit 1 = it was a read.  Flags: the transfer flags
of section 5.  Count: bytes transferred so far, valid for reads and
writes.  (C: A 0x0CEC-0x0D0F, 0x17A3, 0x09CC; B 0x0543-0x0565, 0x1952,
0x1ABB.)

## 3. Bulk commands

One command per bulk OUT packet, command in byte 0.  The firmware takes
commands 1, 3, 4, 5 (C: A 0x0132-0x0156; B 0x009D-0x00B4).

Any other first byte: no reply, bit 7 of the interrupt packet's first
byte is set and a packet sent, and the bulk OUT packet is NOT released,
so the same packet is taken again on every pass until an abort request
(wValue 0xA0, wIndex 0) discards it (C: A 0x09D1-0x09DD; B 0x02B1-0x02C5;
I for the 82357A, whose release test reads OUT4BC).  Error code 1 is
never sent.

### 0x04: write registers

| Byte | Meaning |
|---|---|
| 0 | 0x04 |
| 1 | number of pairs |
| 2.. | pairs: register, value |

Reply on bulk IN, 2 bytes: 0xFB, error code.  Pairs are done in order
and stop at the first error.  No limit on the count is checked; the
pairs must be in the one packet.  (C: A 0x0159-0x017D, 0x0D76-0x0EE2;
B 0x00B7-0x00CE, 0x08C2-0x0A5E.)

### 0x05: read registers

| Byte | Meaning |
|---|---|
| 0 | 0x05 |
| 1 | number of registers |
| 2.. | register numbers |

Reply: 0xFA, error code, then one value per register.  82357A: an
invalid register sets error 3 and ends the list (the reply still carries
a stale byte for it).  82357B: every register is answered and the error
code is that of the last failure (3, or 8 for register 0x0F).  No limit
is checked.  (C: A 0x0180-0x0235; B 0x00D0-0x00ED, 0x11B8-0x1262.)

### Registers

| Register | Write | Read | Source |
|---|---|---|---|
| 0x00 | 9914 interrupt mask 0; value also kept by the firmware | 9914 interrupt status 0 (see section 4: the firmware reads and so clears it itself) | C: A 0x0E85; B 0x0A01 |
| 0x01 | 9914 interrupt mask 1; value kept | 9914 interrupt status 1 (same remark) | C |
| 0x02 | passed to the 9914 | 9914 address status | C |
| 0x03 | 9914 auxiliary command; 0x89 and 0x09 set and clear the firmware's "listener" flag (and the GPIF idle control state, 0x39 or 0x3F); 0x8A and 0x0A set and clear its "talker" flag | 9914 bus status | C: A 0x0E8F-0x0EBD, 0x01E9; B 0x0A0B-0x0A39, 0x122A |
| 0x04 | 9914 address register; value kept as the adapter's own address | the kept value | C: A 0x0E80, 0x01E4; B 0x09FC, 0x1225 |
| 0x05, 0x06 | 9914 serial poll, parallel poll | 9914 (0x06: command pass through) | C |
| 0x07 | 9914 data out | 9914 data in | C |
| 0x08 | sends the value as one bus byte through the 9914 and waits for its byte-out interrupt; error 5 if an abort arrives first | raw GPIF read at address 8 | C: A 0x0DD9, 0x15A7; B 0x093D, 0x14F8 |
| 0x09 | stored | the stored value | C: A 0x0E37; B 0x099B; U purpose |
| 0x0A | hardware control: bits 0-2 to port D bits 0-2; other bits ignored | all 8 bits of port D | C: A 0x0E3D, 0x01CD; B 0x09A1, 0x1207 |
| 0x0B | LEDs: bit 0 = 1 the firmware drives them (READY on, ACCESS on activity); bit 0 = 0: bit 7 ACCESS, bit 6 READY, bit 5 FAIL, 1 = on | port C bits 7-5 as driven (bits 7 and 6 inverted with respect to the write) | C: A 0x0E4D, 0x01D5; B 0x09C9, 0x120C |
| 0x0C | value 1: accepted, nothing done; any other value: error 2 | raw GPIF read | C: A 0x0DFE; B 0x0962 |
| 0x0D | protocol control: bit 0 = send an interrupt packet when a write ends; bit 1 = bit 4 of every interrupt packet's first byte | the written value | C: A 0x0E0A; B 0x096E; U purpose of bit 1 |
| 0x0E | T1 count of the fast-talker waveform (default 0x1C); any value is taken | the written value | C: A 0x0E2E, 0x1A41; B 0x0992, 0x1AC2 |
| 0x0F | 82357A: passed to GPIF address 0x0F. 82357B: sets the EEPROM address (and its I2C address pointer) | 82357A: raw. 82357B: error 8 | C: B 0x09B0, 0x1214 |
| 0x10 | 82357A: passed to GPIF address 0x10. 82357B: WRITES the value to the EEPROM at the address last set | 82357A: raw. 82357B: the next EEPROM byte (sequential read) | C: B 0x09BA, 0x1219 |
| 0x7E | write only: 0xFF does nothing; else sends the value + 0x60 as a bus byte (a secondary address), as register 0x08 does | error 3 | C: A 0x0DE6; B 0x094A |
| above 0x10 | error 3 | error 3 | C |

T1 count unit: one GPIF clock, 20.83 ns at 48 MHz (C that the 82357B sets
IFCONFIG to the internal 48 MHz clock, B 0x147B; the FX manual gives 48
MHz for the internal clock; I that this state is T1).  It applies only
to bytes sent by the GPIF, not to the first and last byte of a write or
to bytes of a write with flag 0x04, which the 9914 times.

Error codes actually produced: 2 (register 0x0C value), 3 (register
number), 5 (bus byte aborted), 8 (82357B register 0x0F read), and 6 and 7
in the abort request's reply.  Codes 1, 4 and 9 are never produced.

### 0x01: write bus bytes

| Byte | Meaning |
|---|---|
| 0 | 0x01 |
| 1 | primary address of the listener (used only without flag 0x08) |
| 2 | secondary address, 0xFF for none (used only without flag 0x08) |
| 3 | flags |
| 4-7 | count, 32 bits, least significant byte first |
| 8.. | data; continues in following packets with no header |

| Flag | Meaning | Source |
|---|---|---|
| 0x01 | EOI with the last byte (auxiliary command feoi before it) | C: A 0x0450, 0x055B; B 0x0890, 0x0B49 |
| 0x02 | not tested by either firmware | C: every test of the flags byte is listed in the annotation files' comments |
| 0x04 | every byte through the 9914 (slow); with 0x10 the firmware also watches the bytes for addresses | C: A 0x02E1, 0x046D; B 0x0193, 0x0A5F |
| 0x08 | do not address | C: A 0x0271; B 0x0130 |
| 0x10 | the bytes are bus commands: tca first, and ATN stays asserted; without it gts first | C: A 0x02AA; B 0x0169 |
| 0x80 | the packet holds only the header; data start at byte 0 of the next packet | C: A 0x0255; B 0x0110 |

Sequence (C: A 0x0238-0x05E9; B 0x00F0-0x01A1, 0x0723-0x08A7,
0x0A5F-0x0BA8, 0x1540-0x1586):

1. Without flag 0x08: tca, UNL, listen address (byte 1 + 0x20), secondary
   (byte 2 + 0x60 unless 0xFF), the adapter's own talk address (register
   4's value + 0x40), then auxiliary command 0x8A (ton).  If this is
   aborted: flags 0x40, the data are dropped.
2. With flag 0x10: tca.  Without: if the firmware's talker flag is clear,
   flags 0x80 and the data are dropped; else gts.
3. Without flag 0x04: if the count exceeds 1 the first byte goes through
   the 9914; the middle bytes go through the GPIF at speed; the last
   byte goes through the 9914, after feoi with flag 0x01.
4. With flag 0x04: every byte through the 9914.  With 0x10 as well, after
   each byte: own listen address -> lon; own talk address -> ton; UNL ->
   lon off; UNT or another talk address -> ton off.
5. A byte sent through the 9914 waits for the byte-out interrupt with no
   timeout of the firmware's; only an abort ends the wait.  The wait is
   on INT0, so interrupt mask 0 must have the byte-out bit (0x10) set or
   no such byte ever completes (C: A 0x15C9-0x15D7, 0x12E0-0x12E5;
   B 0x151A-0x1529, 0x1319-0x131E; I that the 9914 gates its interrupt
   pin by the mask, per its data manual).  This covers register 0x08,
   every addressing sequence, and the first and last byte of a write.
6. End: flags get 0x20 when all bytes went out; the state byte's bit 0 is
   set; with protocol control bit 0 an interrupt packet is sent (section
   4).  There is no bulk IN reply.

"Dropped" data: the firmware sets "flushing" itself and swallows bulk OUT
packets until the header's count is used up or an abort arrives
(C: A 0x0A13-0x0A4B; B 0x0300-0x0348).

82357B only: at the end of a write whose count is below 3 the firmware
releases one more bulk OUT packet than it took (C: B 0x1550-0x1559);
what that does when none is waiting is **U**, and a packet already
queued behind such a write would be lost (**I**).

### 0x03: read bus bytes

| Byte | Meaning |
|---|---|
| 0 | 0x03 |
| 1 | primary address of the talker (used only without flag 0x02, and in a serial poll) |
| 2 | secondary address, 0xFF for none |
| 3 | flags |
| 4-7 | count, 32 bits, least significant byte first |
| 8 | end character |

| Flag | Meaning | Source |
|---|---|---|
| 0x01 | not tested: EOI always ends a read | C |
| 0x02 | do not address | C: A 0x0609; B 0x01C2 |
| 0x04 | end on the end character; reads one byte per GPIF transaction (slow) | C: A 0x06B6; B 0x0256 |
| 0x08 | with 0x02: serial poll (section 8); alone: nothing | C: A 0x063A, 0x09AD; B 0x01EF, 0x0290 |

Sequence (C: A 0x05EC-0x09CF; B 0x01A4-0x02AF, 0x057F-0x0722,
0x0CEF-0x0E0A):

1. Without flag 0x02: tca, UNL, own listen address, talk address (byte 1
   + 0x40), secondary, auxiliary command 0x89 (lon), tca.
2. If the firmware's listener flag is clear: the reply is one byte, flags
   0x80.
3. gts, then bytes are read by the GPIF into bulk IN packets.
4. The reply is the data, in full packets, then one flags byte after the
   last data byte.

| Data length | Reply's end | Source |
|---|---|---|
| data + flags byte do not fill the last packet | short packet ending in the flags byte | C: A 0x092C-0x0936, 0x0766-0x0773; B 0x0688-0x069C |
| data + flags byte exactly fill a packet | that full packet, then a zero-length packet | C: A 0x0938-0x095E, 0x0775-0x079D; B 0x069E-0x06DC |
| data alone exactly fill a packet | that full packet, then a 1-byte packet with the flags | C: A 0x0960-0x097B; B 0x06DE-0x0709 |
| count 0 | 1-byte packet with the flags | C: A 0x09A5-0x09AA; B 0x027D-0x028F |

So a read's reply always ends with a packet shorter than the endpoint's
packet size (64; 512 on a high-speed 82357B).

## 4. Interrupt endpoint

Packets are 8 bytes.  There is one packet buffer; nothing queues.

| Byte | Meaning | Source |
|---|---|---|
| 0 bit 0 | the 9914 raised its interrupt | C: A 0x12F5-0x130E, 0x18BF; B 0x132E-0x134D, 0x185F |
| 0 bit 1 | a write ended (only with protocol control bit 0) | C: A 0x05E0; B 0x157D |
| 0 bit 2 | never set | C |
| 0 bit 4 | copy of protocol control bit 1 | C: A 0x0E0A-0x0E2B; B 0x096E-0x098E |
| 0 bit 7 | invalid bulk command, or a stalled control request | C: A 0x09D1, 0x1993; B 0x02B1, 0x0016 |
| 1 | write-end packet: the transfer flags (section 5) | C: A 0x1778; B 0x16F6 |
| 2-5 | write-end packet: bytes written, least significant first | C |
| 6, 7 | 0xFF or 0xFE, written once at start-up | C: A 0x14D1-0x14E2; B 0x1617-0x1630; U meaning |

When packets are sent:

- 9914 interrupt, no transfer running: the firmware reads interrupt
  status 0 and 1 (which clears them in the chip), and sends a packet
  only if (status 1 AND mask 1) or (status 0 AND 0x4F AND mask 0) is not
  zero, and only if the previous packet has been taken; otherwise the
  event is discarded.  Byte 0 is 0x01 (or 0x11).  The status values are
  not in the packet.  (C: A 0x12A3-0x1321; B 0x12E3-0x1359.)
- 9914 interrupt while a read or write waits on the GPIF or on a bulk
  endpoint: a packet with byte 0 = 0x01 is sent without reading or
  masking the status (dropped if the previous packet is untaken); the
  status registers are read, and INT0 enabled again, at the next pass of
  the command loop.  (C: A 0x18BF, 0x19A8; B 0x185F, 0x19DC.)
- Write end: the firmware waits for the previous packet to be taken
  (an abort ends the wait), then sends byte 0 = 0x02, or 0x03 if a 9914
  interrupt is pending.  (C: A 0x05D0-0x05E9; B 0x1571-0x1583.)
- One packet is armed at start-up, with bytes 0 and 1 zero.
- Bytes 1-5 of a packet that is not a write-end packet are whatever the
  buffer held (C for the 82357A, one buffer; U for the 82357B, whose
  endpoint has more than one).

Consequence (I): the 9914's interrupt status registers cannot be relied
on by the host, because the firmware reads them first.  The SRQ line's
level is in the bus status register (register 3, bit 2 per the TMS9914A
manual), which the firmware does not touch.

## 5. Transfer flags and how a read ends

The same byte ends a read's reply, is byte 1 of the status reply and
byte 1 of the write-end interrupt packet.  Several bits can be set.

| Bit | Set when | Source |
|---|---|---|
| 0x01 | read: END seen (GPIF waveform interrupt) | C: A 0x070B, 0x07FD; B 0x05DE, 0x0D45 |
| 0x02, 0x04 | never | C |
| 0x08 | read with flag 0x04: the byte just read equals the end character, all 8 bits | C: A 0x0719-0x072F; B 0x0D53-0x0D6E |
| 0x10 | abort | C |
| 0x20 | the count was reached (read or write) | C: A 0x0714, 0x08C2, 0x0464; B 0x0D4B, 0x063D, 0x08A1 |
| 0x40 | the firmware's own addressing sequence did not finish (seen as 0x50, with abort, in a read) | C: A 0x02A2, 0x0631; B 0x0162, 0x01EA |
| 0x80 | not addressed: talker flag clear in a write, listener flag clear in a read | C: A 0x02C5, 0x0677; B 0x0180, 0x0224 |

- A read without flag 0x04 ends on END or the count; the end character
  is not compared.
- A read with flag 0x04 ends on END, the end character or the count.
- The firmware has no timeout.  A read or write that the bus does not
  complete lasts until an abort request.

## 6. Addressing

- The adapter talks or listens on the bus when the 9914 is given the
  auxiliary commands ton (0x8A) or lon (0x89); the firmware keeps a
  "talker" and a "listener" flag from every write of 0x8A/0x0A and
  0x89/0x09 to register 3, whoever makes it (C: A 0x0E8F-0x0EBD;
  B 0x0A0B-0x0A39).
- Three ways set them: (1) a read or write without the no-address flag
  (the firmware sends the whole sequence, section 3); (2) command bytes
  written with flags 0x10 and 0x04, in which the firmware recognizes its
  own talk and listen address (register 4's value, all 8 bits + 0x40 or
  + 0x20), UNL, UNT and other talk addresses; (3) the host writing the
  auxiliary commands to register 3.
- Command bytes written with flag 0x10 but without 0x04 are not watched.
- A write of data needs the talker flag, a read the listener flag; else
  flags 0x80 and no bus activity.
- Register 4 must hold the bare address (bits 7-5 zero) for (1) and (2)
  to form the right bytes (I: the firmware adds 0x20 or 0x40 to the whole
  value).

## 7. Abort, flush, reset

Abort request (section 2) sets a flag the transfer loops poll
(C: A 0x0D16; B 0x051E).

| Situation | What the firmware does | Source |
|---|---|---|
| byte going out through the 9914 | auxiliary command 0x0A (ton off) written straight to the 9914, the firmware's talker flag left as it was; byte counted as not sent | C: A 0x15D7-0x15E6; B 0x1529-0x1538 |
| write in the GPIF | GPIF abort; bytes left in the FIFO are counted as not written; flags 0x10; write-end interrupt packet if enabled | C: A 0x0419-0x0434, 0x05A9; B 0x0852-0x087A, 0x1540 |
| read, wIndex bit 0 = 1 (flush) | GPIF abort; what was read is sent with the flags byte (0x10 set) as the normal end of the reply | C: A 0x07D6-0x07E5, 0x0876-0x089F; B 0x05BA-0x05C6, 0x060B-0x0631 |
| read, wIndex bit 0 = 0 | GPIF abort; the reply is abandoned where it is | C |
| after any abort without flush | 82357A: FIFOs flushed, bulk OUT re-armed twice, IN2BC written with 0 four times, IN2CS and IN3CS written with 2.  82357B: up to 3 bulk OUT packets released, endpoint 2 and 6 FIFOs reset. | C: A 0x09E3-0x0A12; B 0x02CC-0x02FF; U whether the 82357A leaves a zero-length packet on bulk IN |
| write, flushing | the rest of the write's bulk OUT data is swallowed until the count is used up or another abort arrives | C: A 0x0A13-0x0A4B; B 0x0300-0x0348 |
| nothing running | the flag is taken at the next pass and the same clean-up done | C |

The state left: the firmware's talker and listener flags unchanged (so
after an aborted 9914 byte the talker flag can be set with the 9914's ton
off); the 9914 is not reset; ATN is as it was.

The "reset" register 0x0C does nothing.  The firmware offers no reset
command; its state is initialized only at start-up and on resume from
suspend.

## 8. What the firmware does at GPIB level, and what it leaves to the host

| Function | Firmware | Source |
|---|---|---|
| Addressing for a write or read | native (without the no-address flags) | section 3 |
| Serial poll | native: read command with flags 0x0A, address in bytes 1 and 2: tca, UNL, own listen address, SPE (0x18), talk address, secondary, lon, tca; gts; the read (count 1 ends it with flags 0x20); then tca, SPD (0x19), UNT, gts.  The listener flag stays set. | C: A tables 0x1701, 0x170F, code 0x063A-0x0671, 0x09AD-0x09C6; B tables 0x16D8, 0x16E6, code 0x01EF-0x021F, 0x0290-0x02A9 |
| EOI on send, END on receive | native | sections 3, 5 |
| SRQ | interrupt packet bit 0 when mask 1 enables the 9914's SRQ bit; line level by reading register 3 | section 4 |
| IFC, REN, local/remote, device clear, trigger, pass control, parallel poll | none: 9914 auxiliary commands and bus commands from the host | C: no such code |
| Timeouts | none | C |

## 9. 82357A and 82357B compared; the 82357B's two uploads

The command set, flags, replies, registers 0x00-0x0E and 0x7E, the
address tables and the GPIF waveforms are the same (C).  Differences:

| | 82357A | 82357B |
|---|---|---|
| Chip, speed | FX, full speed | FX2, high or full speed |
| Endpoints | OUT 0x04, IN 0x82, interrupt 0x86 | OUT 0x06, IN 0x82, interrupt 0x88 |
| Bulk packet | 64 | 512 or 64 |
| Data path | 8051 copies by DMA between endpoint buffers and the GPIF FIFOs | endpoint FIFOs connected to the GPIF; packets committed by the 8051 |
| Registers 0x0F, 0x10 | raw GPIF access | EEPROM address and data |
| Read-registers error | ends the list | goes on; error 8 exists |
| Short writes | - | extra packet release when the count is below 3 |
| Start-up | always sets RENUM and reconnects | skips that if RENUM is set |
| Version string | "82357A (041012-10:21)" | "82357B ()" |

Why the 82357B needs its firmware twice (**I**, and seen on one: its
EEPROM read back through registers 0x0F and 0x10 holds the FX2 header
0xC0 and 7 more bytes at 0 to 7, 0x00 at 8, 0x55 at 9, a 10-character
serial number at 10 to 19, 0xAA at 20; the first upload came back as
0x0518 and the second as 0x0718):

- The first thing either firmware does is read ONE byte from the EEPROM
  at whatever address the chip's boot loader left, and require 0x55 or
  0xFF (C: B 0x100C-0x101F).
- If it is neither, the 82357B firmware sets the EEPROM address to 9,
  disconnects and reconnects without RENUM, and stops (C: B
  0x1884-0x18A6).  The host then sees the adapter return with its boot
  identity (0x0518) at a new address: exactly the reported behavior.
- A second upload starts the firmware with the EEPROM address at 9, the
  serial-number marker; if that byte is 0x55 (or 0xFF) the check passes
  and the adapter renumerates as 0x0718.
- The FX boot loader's header is 9 bytes (FX manual, table 5-7: 0xB4, 6
  ID bytes, a configuration byte, a reserved byte) and the FX2's is 8
  (FX2 manual, table 3-4).  If each boot loader leaves the address after
  its header, the same firmware check reads EEPROM[9] on the 82357A and
  EEPROM[8] on the 82357B.  This would explain one upload for the A and
  two for the B, but how far each boot loader reads is not in the code.
- Nothing in the image patches itself, checks a first run or keeps a
  flag across the two runs other than the EEPROM's address pointer.

## 10. Other findings

- Vendor request wValue 0xC1 answers 0x3E, 0x00 and does nothing.
- 82357B registers 0x0F and 0x10 read and WRITE the EEPROM (the boot
  identity and serial number).
- Serial number: EEPROM bytes 10-19 when byte 9 is 0x55 (C).
- The address tables are in code RAM and patched before use (A
  0x16E9-0x171E; B 0x16C0-0x16F5).
- 82357A: after its own serial-poll addressing the result code is
  written to XDATA 0x2000, where nothing reads it (C: A 0x0661).
- A zero-length bulk OUT packet: the 82357A's loop does not see it; the
  82357B's takes it as a command packet and reads stale buffer contents
  (I: B 0x006F-0x00A1 tests only "not empty").
- Write-registers and read-registers counts are not bounded by the
  firmware.

## What to check on an adapter

1. Status request (wValue 0xB0) returns 6 bytes.  Seen on both.
2. A write's interrupt packet: byte 0 bit 1, byte 1 = 0x20, bytes 2-5 =
   the count.
3. A read of exactly 63 bytes (64k - 1; on a high-speed 82357B 511):
   a zero-length packet follows the full one.  On a high-speed 82357B a
   read ended by a count of 511, and one of 512, each left nothing behind
   for the next read, and a reply of exactly 512 bytes ended by EOI was
   read whole.
4. Read and write without the no-address flags (addresses in bytes 1 and
   2, 0xFF for no secondary): one command per message works.
5. Serial poll by read flags 0x0A, count 1.
6. Write flag 0x02 and read flag 0x01 make no difference.
7. Vendor request wValue 0xC1 answers 0x3E 0x00.
8. 82357B: read register 0x10 repeatedly after writing register 0x0F = 0
   to dump the EEPROM; bytes 7, 8 and 9 settle section 9.  Do not write
   register 0x10.
   Done on one 82357B: section 9.
9. 82357B after the first upload: FAIL LED on, READY off.
10. 82357B: a write of 1 or 2 bytes followed at once by another bulk OUT
    packet: whether that packet is lost.
11. 82357A: whether a bulk IN read after an abort without flush returns
    a zero-length packet.
12. An invalid command byte: interrupt byte 0 bit 7, and the adapter
    deaf until an abort request.
13. Time off the bus at renumeration (about 1.5 s or 3 s expected).
14. T1: register 0x0E count against DAV timing on the bus.
15. Port and pin roles marked U or I in section 1.
16. Seen on both: SET_CONFIGURATION sent to an adapter already configured
    leaves bulk commands unanswered (the control endpoint still answers);
    whether a data toggle is the cause is not established.

## Consequences for pyvisa_agilent82357/adapter.py

Wrong, in priority order:

1. `_put` requires an 8-byte status reply (`_STATUS_SIZE = 8`); the
   firmware returns 6 (section 2).  Every write would raise.  Take 6, or
   take the count from the write-end interrupt packet (bytes 2-5) and
   drop the request.
2. `receive` asks for `count + 1` bytes.  When data + flags byte exactly
   fill packets (count = 64k - 1, or 512k - 1) and the read is ended by
   its count, the zero-length packet that follows is left on bulk IN and
   becomes the "reply" to the next command (section 3).  Ask for more
   than `count + 1`, rounded past a packet boundary.  `READ_CHUNK`
   (16384) is safe; `read_bytes` with such a count is not.
3. `_REGISTER_REPLY_SIZE = 0x20` is not a firmware limit; nothing there
   limits a register reply (section 3).  Harmless at one register.
4. `_RESET` and `RESET_S`: register 0x0C does nothing; the firmware is
   not reset by it (section 7).  State is cleared only by what the setup
   itself writes.  Keep the writes that matter (auxiliary 0x09, 0x0A
   clear the firmware's listener and talker flags).
5. After an aborted write the firmware still sends the write-end
   interrupt packet (flags 0x10).  `_drain_interrupts` with a 10 ms
   timeout may miss it; wait for a packet with bit 1 instead.
6. The interrupt endpoint is read only during a write.  An untaken
   interrupt packet makes the firmware discard 9914 events and makes a
   write's end wait for it to be taken (section 4); harmless while SRQ
   is unused, since the write then reads the endpoint.

Simpler:

7. Let the firmware address: drop `_WRITE_NO_ADDRESS` and
   `_READ_NO_ADDRESS`, put the instrument's address in byte 1 and 0xFF
   in byte 2.  One USB command per message instead of the command
   write, its interrupt wait, its status request and the register
   writes around it (section 3).  Secondary addresses then come free.
8. If addressing stays in the driver: the `auxiliary(_TAKE_CONTROL)` and
   ATN polling in `command`, and the `auxiliary(_STANDBY)` in `send` and
   `receive`, repeat what the firmware does at the start of every write
   and read (tca with flag 0x10, gts otherwise).
9. Interrupt mask 0 must keep the byte-out bit (0x10): the firmware's
   own byte sends depend on it (section 3).  The byte-in bit (0x20) is
   not used by the firmware, which never reads the 9914's data-in
   register; whether it causes interrupt packets during reads is
   unknown.
10. `_WRITE_SLOW_FIRST_BYTE` (0x02) and `_READ_UNTIL_EOI` (0x01) do
    nothing (section 3).  `_WRITE_SLOW` with `_WRITE_ATN` is what makes
    the present addressing work and must stay if commands stay.
11. The flags byte is reliable for the count (0x20), abort (0x10),
    addressing failure (0x40) and not addressed (0x80) too, and can name
    the error instead of "ended with flags".
12. The end-character flag makes a read byte-at-a-time in the firmware.
    Use it only when a termination character is set (as now), and
    prefer EOI where the instrument sends it.

New, allowed by the firmware:

13. Serial poll in one command (section 8).
14. SRQ: interrupt byte 0 bit 0 with mask 1 = SRQ, or polling register
    3.  Do not read interrupt status 1 for it (section 4).
15. Progress of a timed-out transfer: the status request gives the bytes
    transferred and the flags for reads as well as writes.
16. Secondary addressing (byte 2).
17. 82357B: EEPROM dump (serial number, boot identity) through registers
    0x0F and 0x10; never write register 0x10.
18. Telling "no listener" from a slow instrument: not from the firmware;
    only the 9914's own error interrupt, which the firmware reads first.
    Still open.

Unchanged by this analysis: the upload procedure, the USB IDs and
endpoints (confirmed for the firmware-loaded state by the descriptors),
the bring-up register writes (the 9914's, L).
