# Console of a VM whose display is the node's screen

On a laptop that runs its owner's VM on its own panel, the guest's display
device is a qdev-host device that scans out on the panel (`--kms`), and the
laptop's keyboard and touchpad are the guest's through device functions of
their own (v-aux for macOS). The QSM console of such a VM shows the same
picture as the panel, never changes the panel's mode, and brings its own
keyboard and pointer device instead of typing into the guest's physical ones.

## The panel profile

The terminal recognises a VM as the *panel* profile when its config has no
PVE adapter (`vga: none`), no QEMU display and no display adapter in `args`,
and exactly one qdev-host vfio-user device whose unit
(`/etc/qdev-host/units/<VMID>-<ID>.env`) runs

```
qdev-host ... --socket /run/qdev-host/<VMID>-<ID>/vfio.sock \
              --display-p2p /run/qdev-host/<VMID>-<ID>/display.sock [--kms ...]
```

and joins no bus (`--display-bus` makes it the external profile instead).
There is no QSM bus for such a VM: for each console the terminal connects to
that socket (root's, in the device's root-owned runtime directory) and hands
the connection to the media worker, which captures it like the external
profile. The device's Display1 has no clipboard and no audio.

## A physical screen keeps its mode

A display device with `--kms` drives a real screen, whose mode is the
screen's. For it (panel profile, and the external profile when its device has
`--kms`) the worker gets `--fixed-display`: it never sends Console.SetUIInfo,
and answers each browser size request itself as Unsupported, with the error
name `org.qsm.Direct.Error.PhysicalDisplay`. The page then scales the picture
to the window and says why the size stays.

## The console's own keyboard and pointer

The console does not inject into the guest's physical devices. It has devices
of its own, uinput ones that the terminal creates:

| Device | Name | What it is |
|---|---|---|
| keyboard | `qsm-console-<VMID>-keyboard` | every Linux key code; QEMU key numbers from the browser are mapped with keycodemapdb's table |
| pointer | `qsm-console-<VMID>-trackpad` | a two-slot multitouch clickpad, 3528x2006 units at 31 per mm (the ELAN0686 surface) |

The VM's device layer gives them to the guest as one more keyboard and one
more trackpad. With v-aux these are two more functions of the VM, which take
the devices by name, hold them grabbed and stay active whoever has the panel:

```
backend=keyboard,match=qsm-console-<VMID>-keyboard,grab=1,active=always,light=none,keymap=/usr/share/qsm-pve-direct/v-aux-console.keymap
backend=trackpad,match=qsm-console-<VMID>-trackpad,grab=1,active=always
```

The keymap file has no lines: the browser's keys go to the guest as they are
(Meta is Command, Alt is Option), as QEMU's USB keyboard sends them, while
v-aux's shipped table moves a PC keyboard's modifiers to the Mac's places.

The terminal creates a VM's devices when a function of that VM takes them in
this way (`match=` with the device's exact name, `grab=1`, no `dev=`), at
service start and on every configuration reconcile, so they exist before the
guest boots; a trackpad's surface is read when the guest's driver starts. It
keeps them while it runs and removes them when no function takes them any
more. A worker gets copies of the descriptors and writes the browser's input
there instead of the display's Keyboard and Mouse.

Two guards keep the input where it belongs:

- **Only to a grabbed device.** Before writing, the worker tries EVIOCGRAB on
  the device's event node; EBUSY means another reader, the guest's function,
  holds it. Otherwise nothing is written: an ungrabbed uinput keyboard also
  types on the node's own console. The journal says
  `QSM_DIRECT_CONSOLE_INPUT device=keyboard attached=no` once per change.
- **Not to another VM.** A v-aux keyboard function without `dev=` takes every
  keyboard whose name contains its `match=` text (all of them without one).
  If another VM has such a function, the terminal withholds this VM's console
  keyboard and logs `VM <VMID> console keyboard not used: <unit> would take it
  too`. A trackpad function takes only the first touchpad it finds, the node's
  own, unless its `match=` names the console's.

### The pointer on a clickpad

macOS moves its pointer relatively from a trackpad, with its own
acceleration. The worker gets the guest's pointer position from the display
(Display1 MouseSet) and moves a finger by the remaining distance times a gain
in surface units per guest pixel; the gain is learnt from how far the pointer
actually went, so the pointer converges on the browser's position whatever
the guest's tracking speed. A click waits up to 350 ms for the pointer to
arrive, then presses the clickpad under the finger. The right button is a
two-finger click (macOS's default secondary click), a wheel step a two-finger
drag with the content (natural scrolling). A clickpad has no middle button.
A finger near an edge is lifted and put down again in the middle; during a
press it stays at the edge, so a drag is not dropped. Without a pointer
position from the display (a guest that draws its own cursor), the browser's
movement is replayed with the current gain.

## Not covered yet

- The guest side needs one more instance of each v-aux kext (VAuxKeyboard
  with `light=none`, VAuxTrackpad with its own VoodooInput simulator); that
  two instances live together in the guest is for v-aux to verify.
- An absolute pointer function would make the pointer exact without the
  servo; v-aux has none so far.
- Sound: the device's peer-to-peer display has no audio.
