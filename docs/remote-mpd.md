# Network MPD output

Tunes can play through an MPD server on another computer. Tunes keeps the library
and the queue, and sends MPD one track at a time. MPD decodes and plays on that
computer. The DAC and any DSP behind MPD are set up there. Tunes does not
configure them.

## In Tunes

Add the server under **Settings → Audio → Network outputs**: a name, a host, and
a port (6600 unless MPD is on another port). **Test connection** should report
an MPD version. The output then appears in **Output device** as *name (network
MPD)*.

Several servers can be saved. One of them is active at a time. Choosing a local
device again leaves the servers in the list.

While a network output is active:

- The Tunes volume slider, volume keys, and MPRIS volume set MPD's volume when
  MPD has a mixer, and follow changes made by other MPD clients. Without a mixer
  the slider is hidden and the level is set on the endpoint. See
  [Volume](#volume). The keyboard volume keys handled by GNOME still change
  this computer's output, not the network output.
- An endpoint with a fixed level can get a slider with MPD's
  [software volume](#software-volume-for-a-fixed-level-endpoint), set up on the
  MPD computer.
- Tunes does not claim bit-perfect playback; the playback note says "via MPD
  (name)".
- Files from the local library are handed to MPD as `http://` URLs served by
  Tunes. The MPD computer must be able to connect back to this one. Qobuz and
  TIDAL URLs are fetched by MPD itself.
- TIDAL is limited to the lossless URL tier. Hi-res TIDAL is a local DASH
  manifest, and a network MPD cannot open that file.
- If another program already has the sound device open, Tunes reports the output
  as busy. MPD does not retry. Press play again after that program lets go.

## On the MPD computer

MPD has to be reachable on the LAN, and it has to open the device you actually
want to hear.

**Listening.** From the Tunes computer, port 6600 must accept a connection. On
current Debian, `mpd.socket` does that with `ListenStream=6600`, which is every
interface, and `bind_to_address` in `mpd.conf` is ignored while that socket is
in use. If nothing is listening, or the socket is bound to localhost only, set
`bind_to_address "any"` and run `mpd.service` without the socket unit.

**The device.** Name it by the card id from `/proc/asound/cards`, for example
`hw:CARD=DAC,DEV=0`. A card number such as `hw:0,0` can point at a different
card after a reboot.

**Volume.** The `mixer_type` of the output decides whether Tunes can set the
level. See [Volume](#volume). `replaygain` stays `"off"`.

**Sharing the device.** A device with one playback subdevice can be open for
only one program. MPD closes it on pause when `close_on_pause` is `"yes"`,
which is already the default. The other program has to release the device when
it is not playing, too.

**Sample rate.** Tunes sends the stream as it is. MPD should change the bit
depth to what the DAC accepts and leave the rate alone, unless the path after
MPD can play only one rate. Those are two different `allowed_formats` settings.

### The DAC accepts the file's rate

A USB DAC that plays PCM as `S32_LE` at each of its own rates wants one wildcard
entry. `*:32:2` means any rate, 32-bit, stereo. MPD pads 16-bit and 24-bit
samples to 32-bit and does not resample.

```
audio_output {
        type            "alsa"
        name            "DAC"
        device          "hw:CARD=DAC,DEV=0"
        mixer_type      "none"
        auto_resample   "no"
        auto_channels   "no"
        auto_format     "no"
        close_on_pause  "yes"
        allowed_formats "*:32:2"
}
```

`auto_resample "no"` keeps ALSA from resampling a second time. A rate the DAC
cannot play fails, instead of being converted to some other rate.

A list of concrete rates (`44100:32:2 48000:32:2 …`) does not select the file's
rate. MPD uses an entry only when the rate, the bit depth, and the channel
count all match. A 16-bit file matches none of those 32-bit entries, so MPD
falls back to the first entry and plays everything at that rate. A 44.1 kHz
test file hides this, because the fallback and the file are the same rate.

### The path after MPD accepts only one rate

A loopback captured by a DSP at a fixed rate is the other case. Every file has
to become that one format before it reaches the device, so the list contains
that single format and the resampler does the rate change.

```
audio_output {
        type            "alsa"
        name            "To DSP"
        device          "hw:Loopback,0,0"
        mixer_type      "none"
        auto_resample   "no"
        auto_channels   "no"
        auto_format     "no"
        close_on_pause  "yes"
        allowed_formats "192000:32:2"
}
resampler {
        plugin          "soxr"
        quality         "very high"
}
```

Change the device, rate, and bit depth to the format that path actually
accepts.

## Volume

Tunes uses MPD's own volume. Which kind that is, is set on the MPD computer with
`mixer_type` in the `audio_output` block. Tunes cannot change it, and it cannot
tell the kinds apart.

| `mixer_type` | Tunes slider | What changes | Audio samples |
|---|---|---|---|
| `none` | hidden | nothing | unchanged |
| `software` | shown | MPD scales the audio | unchanged only at 100% |
| `hardware` | shown | the sound card's mixer control | not changed by MPD |
| `null` | shown | only a number stored in MPD | unchanged |

Set it explicitly. Without the line, MPD uses `hardware` for an ALSA output that
has a mixer control.

- A DAC with a fixed output level, and a level set elsewhere: `none`.
- A DAC with a fixed output level, and volume control wanted in Tunes:
  [`software`](#software-volume-for-a-fixed-level-endpoint).
- A sound card or DAC whose own volume control works: `hardware`.
- A preamplifier, amplifier or DSP that should follow the slider: `null`, with a
  program that passes the level on.

### Software volume for a fixed-level endpoint

An endpoint without volume control of its own, such as a DAC with a fixed output
level, shows no slider in Tunes with `mixer_type "none"`. Tunes cannot add
software volume itself: MPD decodes the audio, and Tunes cannot change MPD's
settings.

To get volume control, enable MPD's software volume with one line in the
`audio_output` block of `mpd.conf`:

```
        mixer_type      "software"
```

Then [restart MPD](#apply-and-check). The Tunes slider appears.

At 100% the audio is the same as with `none`: 24-bit and 32-bit samples pass
through unchanged, and 16-bit samples are widened to 24-bit with the same
values. Below 100% MPD changes the samples. The level can only go down from
there, so software volume is never louder than `none`.

The scale is not linear. 75% is about -9 dB, 50% about -18 dB, and 25% about
-30 dB.

MPD remembers the software volume in its state file. After a change to
`software`, the output can start at an earlier, lower level.

Tunes has no separate setting that holds a network output at 100%. Leave the
slider at the top for unchanged audio, or use `none`.

### Hardware volume

**Check the level first.** 100% is the maximum of the card's control, which can
be much louder than its current setting. List the controls and the current
level:

```bash
amixer -c DAC scontrols
amixer -c DAC sget PCM
```

Some USB DACs offer a control that has no effect on the output. While music
plays, turn it down by 10 dB and listen:

```bash
amixer -c DAC sset PCM 10dB-
```

`10dB+` turns it back up. If the loudness stays the same, do not use
`hardware`. If it gets quieter, configure the control:

```
        mixer_type      "hardware"
        mixer_device    "hw:CARD=DAC"
        mixer_control   "PCM"
```

Use the card id and control name that `amixer` shows. Other programs that use
the same control, such as another player on that computer, share this level.

### External volume

With `null`, MPD accepts and reports a volume and leaves the audio alone. A
program on the MPD computer waits for MPD's `mixer` events, reads the volume,
and sets the level on the other device. Tunes does not include such a program.
Without it, the slider has no audible effect.

### Apply and check

Restart MPD after a change to `mpd.conf`. This stops playback.

```bash
sudo systemctl restart mpd
```

Settings → Audio → **Test connection** says whether Tunes can control the
server's volume. From any computer on the network, this reads the level (no
`volume` line, or `-1`, means there is none):

```bash
printf 'status\nclose\n' | nc HOST 6600 | grep -E '^(volume|state)'
```

This sets it, and the Tunes slider should follow:

```bash
printf 'setvol 50\nclose\n' | nc HOST 6600
```

### Known limits

- A network output stays at 0 if Tunes quits or switches output while muted.
  Later Tunes shows it as volume 0, not as muted.
- MPD's PulseAudio mixer reports a volume only while its output is open, so the
  slider can appear and disappear with playback.
- If you drag the slider while another client changes the volume, the slider
  level wins when you move it again.
- A server that refuses `setvol` (for example one that requires a password)
  cannot be controlled.

## Check

While a track is playing, the card's `hw_params` shows the rate and format the
device opened:

```bash
cat /proc/asound/cardN/pcm0p/sub0/hw_params
```

For a DAC in the first setup, a 96 kHz file shows `rate: 96000` and
`format: S32_LE`. After stop, the subdevice status is `closed`. With
`mixer_type "none"`, the ALSA mixer value is the same as before playback.
